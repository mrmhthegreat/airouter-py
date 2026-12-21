"""Long conversations: bringing earlier turns back, and summarizing what no longer fits.

A chat can run for hundreds of turns, far more than a free model accepts. Two ways to keep one
chat going (``Request.context_mode``):

* ``recent``: the last N turns word for word; older turns are dropped when they do not fit in
  ``context_chars``. Simple and predictable.
* ``summary``: the last N turns word for word PLUS a short rolling summary of everything older. The
  summary is written by one of the pool's own models, saved with the conversation, and refreshed in
  batches, so a chat can run on and still remember what it was about.

If a summary cannot be written (every model is rate limited, say) the request still goes through:
the older turns are left out and ``Response.context.warning`` says so. Summaries are deleted
together with the conversation's history.
"""
from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Optional

from ._locks import KeyedLocks
from .router_history import MAX_HISTORY_TURNS
from .types import (
    DEFAULT_TENANT_ID,
    HISTORY_CHAT,
    AirouterError,
    BadRequestError,
    ContextInfo,
    ContextSummary,
    ErrNoProviders,
    ErrNotFound,
    ErrUnknownTenant,
    HistoryEntry,
    HistoryQuery,
    Message,
    Request,
)

if TYPE_CHECKING:  # pragma: no cover
    from .router import Router

CONTEXT_RECENT = "recent"
CONTEXT_SUMMARY = "summary"

DEFAULT_CONTEXT_CHARS = 60_000
MAX_CONTEXT_CHARS = 400_000
DEFAULT_KEEP_TURNS = 6
SUMMARY_MAX_CHARS = 8_000     # the summary is cut to this
SUMMARY_BATCH_CHARS = 4_000   # older text that piles up before the summary is refreshed (saves requests)
SUMMARY_CHUNK_CHARS = 18_000  # transcript sent to the summarizer per call
SUMMARY_SIDE_MAX = 6_000      # one side of one turn is cut to this when summarizing
MAX_SUMMARY_ROUNDS = 6
MAX_CONVERSATION_TURNS = 1000

SUMMARIZER_SYSTEM = (
    "You keep a running summary of a conversation between a user and an AI assistant, so the conversation can go "
    "on later without the full text. Write in the language the conversation uses. Keep: the user's goals and "
    "preferences, facts, names, numbers, decisions made, results reached, open questions, and any code, file names, "
    "commands or identifiers that matter. Leave out greetings and repetition. Never invent anything. "
    "Answer with the summary only, as plain text, under 500 words.")


def check_context_mode(mode: str) -> None:
    if mode not in ("", CONTEXT_RECENT, CONTEXT_SUMMARY):
        raise BadRequestError(f'context_mode must be "{CONTEXT_RECENT}" or "{CONTEXT_SUMMARY}"')


def _context_limit(req: Request) -> int:
    if req.context_chars < 0 or req.context_chars > MAX_CONTEXT_CHARS:
        raise BadRequestError(f"context_chars must be between 1 and {MAX_CONTEXT_CHARS}")
    return req.context_chars or DEFAULT_CONTEXT_CHARS


def _require_history_tenant(r: "Router", tenant_id: str) -> None:
    t = r.store.tenant_by_id(tenant_id)
    if t is None:
        raise ErrUnknownTenant()
    if t.no_history:
        raise BadRequestError("history is turned off for this tenant")


def _user_text(e: HistoryEntry) -> str:
    if e.attachments:
        return (e.prompt + "\n[earlier attachments, not sent again: "
                + ", ".join(a.filename for a in e.attachments) + "]")
    return e.prompt


def _cost(e: HistoryEntry) -> int:
    return len(_user_text(e)) + len(e.response)


def with_history_context(r: "Router", req: Request) -> tuple[Request, ContextInfo]:
    """Put earlier turns of the conversation, from saved history, in front of the request.

    The saved entry of THIS request keeps only what the caller sent, so history does not grow with
    every turn.
    """
    if req.history_turns < 0 or req.history_turns > MAX_HISTORY_TURNS:
        raise BadRequestError(f"history_turns must be between 1 and {MAX_HISTORY_TURNS}")
    if not req.conversation_id:
        raise BadRequestError("history_turns needs a conversation_id")
    if not r._hist.opts.enabled:
        raise BadRequestError("history_turns needs history to be turned on")
    limit = _context_limit(req)
    _require_history_tenant(r, req.tenant_id)
    cur = list(req.messages) or ([Message("user", req.prompt)] if req.prompt else [])
    info = ContextInfo(mode=req.context_mode or CONTEXT_RECENT, limit=limit)
    summary, n_summarized = "", 0
    verbatim: list[HistoryEntry] = []  # oldest first

    if info.mode == CONTEXT_SUMMARY:
        cur_chars = len(req.system) + sum(len(m.content) for m in cur)
        summary, n_summarized, verbatim = _fold_older_turns(
            r, req.tenant_id, req.conversation_id, req.history_turns or DEFAULT_KEEP_TURNS, False, limit, cur_chars, info)
    else:
        entries, _ = r.store.list_history(HistoryQuery(
            tenant_id=req.tenant_id, kind=HISTORY_CHAT, conversation_id=req.conversation_id,
            status="ok", limit=req.history_turns))
        budget = limit
        for e in entries:  # newest first
            if not (e.response or "").strip():
                continue
            c = _cost(e)
            if c > budget:
                info.trimmed = True
                break
            budget -= c
            verbatim.insert(0, e)

    msgs: list[Message] = []
    for e in verbatim:
        msgs += [Message("user", _user_text(e)), Message("assistant", e.response)]
        info.chars_used += _cost(e)
    info.turns_sent = len(verbatim)
    system = req.system
    if summary:
        note = (f"Summary of the earlier part of this conversation ({n_summarized} earlier turns, condensed so the chat "
                f"can go on):\n{summary}\n\nTreat it as background. The most recent turns follow word for word.")
        system = f"{system}\n\n{note}" if system else note
        info.chars_used += len(summary)
        info.summary_chars, info.turns_summarized = len(summary), n_summarized
    return dataclasses.replace(req, system=system, messages=msgs + cur, prompt=""), info


def _conversation_turns(r: "Router", tenant_id: str, conv_id: str) -> list[HistoryEntry]:
    """The answered chat turns of a conversation, oldest first."""
    out: list[HistoryEntry] = []
    cursor = ""
    while len(out) < MAX_CONVERSATION_TURNS:
        page, cursor = r.store.list_history(HistoryQuery(
            tenant_id=tenant_id, kind=HISTORY_CHAT, conversation_id=conv_id, status="ok", limit=200, cursor=cursor))
        out += [e for e in page if (e.response or "").strip()]
        if not cursor:
            break
    out.reverse()
    return out


_summary_locks = KeyedLocks()  # one summary of a conversation is built at a time


def _fold_older_turns(r: "Router", tenant_id: str, conv_id: str, keep: int, force: bool, limit: int, cur_chars: int,
                      info: ContextInfo) -> tuple[str, int, list[HistoryEntry]]:
    """Decide which turns stay word for word (the last ``keep``, within the budget) and fold the older ones
    into the conversation's saved summary when that is worthwhile (or when ``force`` is set).

    Returns the summary to use, how many turns it stands for, and the turns to send word for word.
    """
    with _summary_locks.hold(tenant_id, conv_id):
        entries = _conversation_turns(r, tenant_id, conv_id)
        saved = r.store.get_context_summary(tenant_id, conv_id) or ContextSummary()
        text, n_sum = saved.text, saved.turns
        unc = [e for e in entries if e.id > saved.covers_until]  # not in the summary yet (ids sort in time order)
        budget = max(0, limit - cur_chars - min(SUMMARY_MAX_CHARS, limit // 3))
        start, used = len(unc), 0
        while start > 0 and len(unc) - start < keep:
            c = _cost(unc[start - 1])
            if used + c > budget:
                break
            used += c
            start -= 1
        older, recent = unc[:start], unc[start:]
        older_cost = sum(_cost(e) for e in older)
        if not older or not (force or older_cost >= SUMMARY_BATCH_CHARS
                             or len(text) + older_cost + used + cur_chars > limit):
            return text, n_sum, unc  # small enough: keep the older turns word for word too
        why = ""
        try:
            new_text, covered = _summarize_turns(r, tenant_id, text, older)
        except AirouterError as e:
            new_text, covered, why = text, 0, f" ({e})"
        if covered == 0:
            info.trimmed = True
            msg = "could not write the summary" + why
            info.warning = msg + "; older turns were left out and will be summarized on a later message"
            if force:
                raise ErrNoProviders(msg)
            return text, n_sum, recent
        total = n_sum + covered
        try:
            r.store.save_context_summary(ContextSummary(
                tenant_id=tenant_id, conversation_id=conv_id, text=new_text,
                covers_until=older[covered - 1].id, turns=total))
        except Exception as e:  # noqa: BLE001
            info.warning = f"the summary was written but could not be saved: {e}"
        info.new_summary = True
        if covered < len(older):
            info.trimmed = True
            info.warning = (f"the conversation is long: {len(older) - covered} older turns will be summarized "
                            "on the next messages")
        return new_text, total, recent


def _transcript(e: HistoryEntry) -> str:
    def cut(s: str) -> str:
        return s[:SUMMARY_SIDE_MAX] + " […]" if len(s) > SUMMARY_SIDE_MAX else s
    return f"User: {cut(_user_text(e))}\nAssistant: {cut(e.response)}\n\n"


def _summarize_turns(r: "Router", tenant_id: str, prev: str, turns: list[HistoryEntry]) -> tuple[str, int]:
    """Fold turns into ``prev``, in rounds if there is a lot of text. Returns the new summary and how many
    of the turns it includes (fewer than all when there were too many for one go)."""
    cur, i = prev, 0
    for _ in range(MAX_SUMMARY_ROUNDS):
        if i >= len(turns):
            break
        batch, j = "", i
        while j < len(turns):
            t = _transcript(turns[j])
            if batch and len(batch) + len(t) > SUMMARY_CHUNK_CHARS:
                break
            batch += t
            j += 1
        try:
            out = r._generate(Request(
                tenant_id=tenant_id, system=SUMMARIZER_SYSTEM, temperature=0.2, max_tokens=1500,
                prompt=f"Existing summary:\n{cur or '(none yet)'}\n\nNew turns to fold in:\n{batch}\n"
                       "Write the updated summary.")).text.strip()
        except AirouterError:
            if i > 0:
                break  # keep what the earlier rounds achieved
            raise
        if not out:
            break
        cur, i = (out[:SUMMARY_MAX_CHARS] + " […]" if len(out) > SUMMARY_MAX_CHARS else out), j
    return cur, i


def conversation_summary(r: "Router", tenant_id: str, conv_id: str) -> Optional[ContextSummary]:
    return r.store.get_context_summary(tenant_id or DEFAULT_TENANT_ID, conv_id)


def summarize_conversation(r: "Router", tenant_id: str, conv_id: str, keep: int = 0) -> ContextSummary:
    """Summarize a conversation now, keeping the last ``keep`` turns out of the summary (0 = summarize
    everything). Raises ``ErrNotFound`` when there is nothing to summarize yet."""
    tenant_id = tenant_id or DEFAULT_TENANT_ID
    if not conv_id:
        raise BadRequestError("a conversation id is required")
    if keep < 0 or keep > MAX_HISTORY_TURNS:
        raise BadRequestError(f"keep must be between 0 and {MAX_HISTORY_TURNS}")
    if not r._hist.opts.enabled:
        raise BadRequestError("summaries need history to be turned on")
    _require_history_tenant(r, tenant_id)
    _fold_older_turns(r, tenant_id, conv_id, keep, True, DEFAULT_CONTEXT_CHARS, 0, ContextInfo())
    s = r.store.get_context_summary(tenant_id, conv_id)
    if s is None:
        raise ErrNotFound()
    return s


def fork_conversation(r: "Router", tenant_id: str, from_id: str, new_id: str) -> ContextSummary:
    """Start a new conversation that carries the old one forward as a summary. The old one is left as it is."""
    tenant_id = tenant_id or DEFAULT_TENANT_ID
    if not new_id or new_id == from_id:
        raise BadRequestError("the new conversation needs its own id")
    s = summarize_conversation(r, tenant_id, from_id, 0)
    r.store.save_context_summary(ContextSummary(tenant_id=tenant_id, conversation_id=new_id, text=s.text, turns=s.turns))
    seed = r.store.get_context_summary(tenant_id, new_id)
    assert seed is not None
    return seed


__all__ = ["CONTEXT_RECENT", "CONTEXT_SUMMARY", "check_context_mode", "with_history_context",
           "conversation_summary", "summarize_conversation", "fork_conversation"]
