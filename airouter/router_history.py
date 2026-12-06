"""Saved request history: recording, conversation context, listing and deletion.

Python port of ``pkg/router/history.go``.

When history is enabled, every ``generate``, ``speak``, ``transcribe`` and
``embed`` call is saved in the database with its prompt, response, provider,
model, tokens, latency and failed attempts. Files you attach are **not** stored
(only name, type, size and a SHA-256 fingerprint), audio is not stored, and
embeddings store only counts.

A tenant can opt out (``Tenant.no_history``) and a single request can opt out
(``no_history`` on the request). Saved history can be listed, searched, deleted
and purged by age.
"""
from __future__ import annotations

import dataclasses
import hashlib
import secrets
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

from .types import (
    DEFAULT_TENANT_ID,
    HANDLED_SKIPPED,
    HISTORY_CHAT,
    HISTORY_EMBED,
    HISTORY_SPEAK,
    HISTORY_TRANSCRIBE,
    AirouterError,
    AllFailedError,
    Attachment,
    AttachmentResult,
    Attempt,
    BadRequestError,
    ConversationSummary,
    ErrNotFound,
    ErrUnknownTenant,
    HistoryDelete,
    HistoryEntry,
    HistoryQuery,
    Message,
    Request,
    Response,
)

if TYPE_CHECKING:  # pragma: no cover
    from .router import Router

MAX_HISTORY_CONTEXT_CHARS = 60_000
MAX_HISTORY_TURNS = 50
MAX_METADATA_PAIRS = 20


@dataclass
class HistoryOptions:
    """Controls saving of requests and responses. Off by default in the library."""

    enabled: bool = False
    max_body_bytes: int = 256 << 10  # longest prompt or response saved, per part; longer is cut and marked truncated
    retention: float = 0.0           # seconds. 0 = keep until deleted; otherwise older entries are removed
    #                                  (checked at most hourly, when a new entry is saved)

    def with_defaults(self) -> "HistoryOptions":
        o = dataclasses.replace(self)
        if o.max_body_bytes <= 0:
            o.max_body_bytes = 256 << 10
        return o


class HistState:
    def __init__(self, opts: HistoryOptions) -> None:
        self.opts = opts.with_defaults()
        self.mu = threading.Lock()
        self.last_purge = 0.0
        self.last_ns = 0  # last number used in an entry id, so ids only ever increase


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def new_history_id(r: "Router", now: float) -> tuple[str, int]:
    """Make an id that sorts in creation order, plus its nanosecond timestamp.

    Two requests in the same clock tick still get increasing ids, because saved
    history is ordered by time and then by id, and a conversation replayed to a
    model must come back in the order it happened.
    """
    ns = int(now * 1e9)
    with r._hist.mu:
        if ns <= r._hist.last_ns:
            ns = r._hist.last_ns + 1
        r._hist.last_ns = ns
    return f"h_{ns:016x}{secrets.token_hex(4)}", ns


def clip(s: str, max_bytes: int) -> tuple[str, bool]:
    """Cut ``s`` to at most ``max_bytes`` UTF-8 bytes without splitting a character."""
    raw = (s or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return s or "", False
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True


def clean_metadata(m: Optional[dict[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (m or {}).items():
        if len(out) >= MAX_METADATA_PAIRS:
            break
        k, _ = clip(str(k).strip(), 64)
        v, _ = clip(str(v), 256)
        if k:
            out[k] = v
    return out


def history_on(r: "Router", tenant_id: str, no_history: bool) -> bool:
    """Should this request be saved?"""
    if not r._hist.opts.enabled or no_history:
        return False
    try:
        t = r.store.tenant_by_id(tenant_id)
    except Exception:  # noqa: BLE001
        return False
    return t is not None and not t.no_history


def attempts_of(err: Optional[BaseException]) -> list[Attempt]:
    if isinstance(err, (AllFailedError, BadRequestError)):
        return list(getattr(err, "attempts", []) or [])
    return []


def save_entry(r: "Router", e: HistoryEntry) -> str:
    """Write one entry. Never fails the request: errors are only logged."""
    mx = r._hist.opts.max_body_bytes
    e.prompt, t1 = clip(e.prompt, mx)
    e.response, t2 = clip(e.response, mx)
    e.system, t3 = clip(e.system, mx)
    t_msgs = False
    for m in e.messages:
        m.content, t = clip(m.content, mx)
        t_msgs = t_msgs or t
    e.truncated = e.truncated or t_msgs or t1 or t2 or t3
    e.metadata = clean_metadata(e.metadata)
    e.error, _ = clip(e.error, 4096)
    try:
        r.store.add_history(e)
    except Exception as ex:  # noqa: BLE001
        r.logf("airouter: saving history failed: %s", ex)
        return ""
    _maybe_purge(r)
    return e.id


def _maybe_purge(r: "Router") -> None:
    ret = r._hist.opts.retention
    if ret <= 0:
        return
    now = r.now()
    with r._hist.mu:
        due = now - r._hist.last_purge > 3600
        if due:
            r._hist.last_purge = now
    if due:
        try:
            r.store.purge_history_before(int((now - ret) * 1e9))
        except Exception as ex:  # noqa: BLE001
            r.logf("airouter: purging history failed: %s", ex)


def base_entry(r: "Router", kind: str, tenant_id: str, conversation: str, start: float,
               err: Optional[BaseException]) -> HistoryEntry:
    hid, ns = new_history_id(r, start)
    e = HistoryEntry(id=hid, tenant_id=tenant_id, created_ns=ns, kind=kind,
                     conversation_id=conversation, status="ok")
    if err is not None:
        e.status, e.error, e.attempts = "error", str(err), attempts_of(err)
    return e


def history_messages(req: Request) -> list[Message]:
    """What the caller sent, as messages, with attachment BYTES removed."""
    msgs: list[Message] = []
    if req.messages:
        msgs.extend(dataclasses.replace(m, attachments=list(m.attachments)) for m in req.messages)
    elif req.prompt:
        msgs.append(Message(role="user", content=req.prompt))
    if req.attachments:
        for m in reversed(msgs):
            if m.role == "user":
                m.attachments = list(m.attachments) + list(req.attachments)
                break
    for m in msgs:
        m.attachments = [Attachment(filename=a.filename, mime_type=a.mime_type) for a in m.attachments]  # no data
    return msgs


def last_user_text(msgs: list[Message]) -> str:
    for m in reversed(msgs):
        if m.role == "user":
            return m.content
    return ""


def failed_attachment_meta(req: Request) -> list[AttachmentResult]:
    from .attach import detect_kind  # local import: attach depends on router types only

    out: list[AttachmentResult] = []

    def add(items: list[Attachment]) -> None:
        for a in items:
            try:
                kind, mime, _ = detect_kind(a)
            except AirouterError:
                kind, mime = "unknown", a.mime_type
            out.append(AttachmentResult(
                filename=a.filename, kind=kind, mime_type=mime, size=len(a.data),
                sha256=hashlib.sha256(a.data).hexdigest(), handling=HANDLED_SKIPPED, note="the request failed"))

    for m in req.messages:
        add(m.attachments)
    add(req.attachments)
    return out


def with_history_context(r: "Router", req: Request) -> Request:
    """Put the last N turns of the conversation, from saved history, in front of the request.

    The saved entry of THIS request keeps only what the caller sent, so history
    does not grow with every turn.
    """
    if req.history_turns < 0 or req.history_turns > MAX_HISTORY_TURNS:
        raise BadRequestError(f"history_turns must be between 1 and {MAX_HISTORY_TURNS}")
    if not req.conversation_id:
        raise BadRequestError("history_turns needs a conversation_id")
    if not r._hist.opts.enabled:
        raise BadRequestError("history_turns needs history to be turned on")
    t = r.store.tenant_by_id(req.tenant_id)
    if t is None:
        raise ErrUnknownTenant()
    if t.no_history:
        raise BadRequestError("history is turned off for this tenant")
    entries, _ = r.store.list_history(HistoryQuery(
        tenant_id=req.tenant_id, kind=HISTORY_CHAT, conversation_id=req.conversation_id,
        status="ok", limit=req.history_turns))
    turns: list[tuple[Message, Message]] = []  # newest first
    budget = MAX_HISTORY_CONTEXT_CHARS
    for e in entries:
        if not (e.response or "").strip():
            continue
        user = e.prompt
        if e.attachments:
            user += "\n[earlier attachments, not sent again: " + ", ".join(a.filename for a in e.attachments) + "]"
        cost = len(user) + len(e.response)
        if cost > budget:
            break
        budget -= cost
        turns.append((Message("user", user), Message("assistant", e.response)))
    msgs: list[Message] = []
    for u, a in reversed(turns):  # oldest first
        msgs.extend((u, a))
    cur = list(req.messages)
    if not cur and req.prompt:
        cur = [Message("user", req.prompt)]
    return dataclasses.replace(req, messages=msgs + cur, prompt="")


# ---------------------------------------------------------------------------
# wrappers: the public entry points that save history around the core call
# ---------------------------------------------------------------------------


def generate_with_history(r: "Router", req: Request) -> Response:
    start = r.now()
    if not req.tenant_id:
        req.tenant_id = DEFAULT_TENANT_ID
    sent = req
    if req.history_turns != 0:
        req = with_history_context(r, req)
    resp: Optional[Response] = None
    err: Optional[BaseException] = None
    try:
        resp = r._generate(req)
        return resp
    except AirouterError as ex:
        err = ex
        raise
    except Exception as ex:  # noqa: BLE001
        err = ex
        raise
    finally:
        if history_on(r, sent.tenant_id, sent.no_history):
            e = base_entry(r, HISTORY_CHAT, sent.tenant_id, sent.conversation_id, start, err)
            e.system, e.metadata = sent.system, dict(sent.metadata)
            e.messages = history_messages(sent)
            e.prompt = last_user_text(e.messages)
            if resp is not None:
                e.provider, e.model, e.own, e.tokens, e.latency_ms = resp.provider, resp.model, resp.own, resp.tokens, resp.latency_ms
                e.response, e.attempts, e.attachments = resp.text, resp.attempts, list(resp.attachments)
            else:
                e.latency_ms = int((r.now() - start) * 1000)
                e.attachments = failed_attachment_meta(sent)
            hid = save_entry(r, e)
            if hid and resp is not None:
                resp.id = hid


def _run_with_history(r: "Router", kind: str, tenant_id: str, conversation_id: str, no_history: bool,
                      call: Callable[[], Any], fill: Callable[[HistoryEntry, Any], None],
                      prepare: Callable[[HistoryEntry], None]) -> Any:
    start = r.now()
    resp: Any = None
    err: Optional[BaseException] = None
    try:
        resp = call()
        return resp
    except Exception as ex:  # noqa: BLE001
        err = ex
        raise
    finally:
        if history_on(r, tenant_id, no_history):
            e = base_entry(r, kind, tenant_id, conversation_id, start, err)
            prepare(e)
            if resp is not None:
                fill(e, resp)
            hid = save_entry(r, e)
            if hid and resp is not None:
                resp.id = hid


def speak_with_history(r: "Router", req) -> Any:
    if not req.tenant_id:
        req.tenant_id = DEFAULT_TENANT_ID

    def prepare(e: HistoryEntry) -> None:
        e.prompt = req.text
        e.metadata = {"voice": req.voice, "format": req.format, "language": req.language}

    def fill(e: HistoryEntry, resp) -> None:
        e.provider, e.model, e.own, e.latency_ms, e.attempts = resp.provider, resp.model, resp.own, resp.latency_ms, resp.attempts
        e.metadata["voice"], e.metadata["format"] = resp.voice, resp.format
        e.metadata["audio_bytes"] = str(len(resp.audio))

    return _run_with_history(r, HISTORY_SPEAK, req.tenant_id, req.conversation_id, req.no_history,
                             lambda: r._speak(req), fill, prepare)


def transcribe_with_history(r: "Router", req) -> Any:
    if not req.tenant_id:
        req.tenant_id = DEFAULT_TENANT_ID

    def prepare(e: HistoryEntry) -> None:
        e.prompt = f"(audio file {req.filename}, {len(req.audio)} bytes)"
        e.metadata = {"language": req.language, "filename": req.filename}

    def fill(e: HistoryEntry, resp) -> None:
        e.provider, e.model, e.own, e.latency_ms, e.attempts, e.response = (
            resp.provider, resp.model, resp.own, resp.latency_ms, resp.attempts, resp.text)

    return _run_with_history(r, HISTORY_TRANSCRIBE, req.tenant_id, req.conversation_id, req.no_history,
                             lambda: r._transcribe(req), fill, prepare)


def embed_with_history(r: "Router", req) -> Any:
    if not req.tenant_id:
        req.tenant_id = DEFAULT_TENANT_ID

    def prepare(e: HistoryEntry) -> None:
        e.prompt = f"({len(req.texts)} texts, {sum(len(t) for t in req.texts)} characters)"

    def fill(e: HistoryEntry, resp) -> None:
        e.provider, e.model, e.own, e.tokens, e.latency_ms, e.attempts = (
            resp.provider, resp.model, resp.own, resp.tokens, resp.latency_ms, resp.attempts)
        e.metadata = {"dimensions": str(resp.dimensions)}

    return _run_with_history(r, HISTORY_EMBED, req.tenant_id, req.conversation_id, req.no_history,
                             lambda: r._embed(req), fill, prepare)


# ---------------------------------------------------------------------------
# reading and deleting history
# ---------------------------------------------------------------------------


def list_history(r: "Router", q: HistoryQuery) -> tuple[list[HistoryEntry], str]:
    """A tenant's saved entries, newest first, with a cursor for the next page.

    Works even when saving is switched off (older entries stay readable).
    """
    if not q.tenant_id:
        q = dataclasses.replace(q, tenant_id=DEFAULT_TENANT_ID)
    return r.store.list_history(q)


def get_history(r: "Router", tenant_id: str, id: str) -> HistoryEntry:
    e = r.store.get_history(tenant_id or DEFAULT_TENANT_ID, id)
    if e is None:
        raise ErrNotFound()
    return e


def delete_history(r: "Router", tenant_id: str, d: HistoryDelete) -> int:
    """Remove entries of one tenant. Refuses an empty filter so a missing parameter can
    never wipe everything; set ``all=True`` explicitly."""
    if not d.ids and not d.conversation_id and not d.before_ns and not d.all:
        raise BadRequestError("say what to delete: ids, a conversation, entries before a date, or all")
    return r.store.delete_history(tenant_id or DEFAULT_TENANT_ID, d)


def conversation_title(prompt: str) -> str:
    """The first prompt on one line, cut to 80 characters."""
    t = " ".join((prompt or "").split())
    return t[:80] + "…" if len(t) > 80 else t


def conversations(r: "Router", tenant_id: str, limit: int = 0) -> list[ConversationSummary]:
    cs = r.store.list_conversations(tenant_id or DEFAULT_TENANT_ID, limit)
    for c in cs:
        c.title = conversation_title(c.title)
    return cs


def conversation(r: "Router", tenant_id: str, id: str) -> list[HistoryEntry]:
    """Every saved entry of one conversation, oldest first (at most 1000)."""
    tenant_id = tenant_id or DEFAULT_TENANT_ID
    allv: list[HistoryEntry] = []
    cursor = ""
    for _ in range(5):
        es, nxt = r.store.list_history(HistoryQuery(tenant_id=tenant_id, conversation_id=id, limit=200, cursor=cursor))
        allv.extend(es)
        if not nxt or not es:
            break
        cursor = nxt
    if not allv:
        raise ErrNotFound()
    allv.reverse()  # the store gives newest first
    return allv


def purge_history(r: "Router", older_than: float) -> int:
    """Remove entries of every tenant older than ``older_than`` seconds."""
    if older_than <= 0:
        raise BadRequestError("give a positive age")
    return r.store.purge_history_before(int((r.now() - older_than) * 1e9))


def set_tenant_history(r: "Router", tenant_id: str, enabled: bool) -> None:
    r.store.set_tenant_history(tenant_id, not enabled)
