"""More HTTP routes: history, conversations, voices, embeddings,
overview, tenant cap updates, attachments (multipart and OpenAI content parts).

Registered by :func:`airouter.server.new_handler`.
"""
from __future__ import annotations

import base64
import binascii
import json as _json
import re
import secrets
from typing import Any
from urllib.parse import unquote_to_bytes

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse, Response

from . import server_common as S
from .router import Router
from .types import (
    CATEGORY_EMBED,
    DEFAULT_TENANT_ID,
    AirouterError,
    Attachment,
    CloneVoiceRequest,
    EmbedRequest,
    ErrNotFound,
    HistoryDelete,
    HistoryQuery,
    VoiceSample,
)

PREVIEW_CHARS = 500
MAX_UPLOAD_BYTES = 48 << 20


async def run(fn, *args, **kwargs):
    """Run a blocking router call in a worker thread so it never freezes the event loop."""
    return await run_in_threadpool(fn, *args, **kwargs)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def truthy(v: Any) -> bool:
    return str(v or "").strip().lower() in ("1", "t", "true", "yes", "y", "on")


def first_non_empty(*vs: str) -> str:
    return next((v for v in vs if v), "")


def history_headers(req: StarletteRequest) -> tuple[str, bool]:
    """``X-Conversation-ID`` groups requests; ``X-AIRouter-No-History: 1`` skips saving."""
    return (req.headers.get("X-Conversation-ID", "").strip(),
            req.headers.get("X-AIRouter-No-History", "").strip().lower() in ("1", "true", "yes"))


def max_wait_param(req: StarletteRequest) -> float:
    """``?max_wait=5s`` (or just ``5``): how long to wait for a briefly rate-limited provider.
    Absent or invalid = router default. Capped at 2 minutes."""
    v = req.query_params.get("max_wait", "").strip()
    if not v:
        return 0.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m)?", v)
    if not m:
        return 0.0
    n = float(m.group(1)) * {"ms": 0.001, "s": 1, "m": 60, None: 1}[m.group(2)]
    return min(n, 120.0)


def parse_when_ns(v: str) -> int:
    """``2026-11-20`` or ``2026-11-20T10:00:00Z`` to unix nanoseconds; '' = 0."""
    v = (v or "").strip()
    if not v:
        return 0
    from datetime import datetime, timezone
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            d = datetime.strptime(v.replace("Z", "+0000"), fmt)
        except ValueError:
            continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp()) * 1_000_000_000
    raise ValueError(f"{v!r} is not a time: use 2026-11-20 or 2026-11-20T10:00:00Z")


def clip_runes(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s


def _oai_err(code: int, typ: str, msg: str) -> JSONResponse:
    return JSONResponse({"error": {"message": msg, "type": typ, "code": code, "param": None}}, status_code=code)


def _err(code: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code)


# ---------------------------------------------------------------------------
# attachments in requests
# ---------------------------------------------------------------------------

_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
        "application/pdf": ".pdf"}


def decode_data_uri(u: str) -> tuple[str, bytes]:
    """Read ``data:<mime>;base64,<data>``. Anything else (http(s) URLs, file ids) is refused:
    airouter never fetches a URL on a caller's behalf."""
    if not u.startswith("data:"):
        raise ValueError("only data: URIs with base64 content are supported; "
                         "airouter does not download images or files from URLs")
    rest = u[len("data:"):]
    comma = rest.find(",")
    if comma < 0:
        raise ValueError("malformed data: URI")
    meta, payload = rest[:comma], rest[comma + 1:]
    if meta.endswith(";base64"):
        mime = meta[: -len(";base64")]
        pad = "=" * (-len(payload) % 4)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                return mime, dec(payload + pad)
            except (binascii.Error, ValueError):
                continue
        raise ValueError("data: URI is not valid base64")
    return meta, unquote_to_bytes(payload)


def parse_content(raw: Any) -> tuple[str, list[Attachment]]:
    """A message's content: a string, or a list of parts. Text parts are joined; ``image_url``,
    ``file`` and ``input_audio`` parts become attachments."""
    if raw is None:
        return "", []
    if isinstance(raw, str):
        return raw, []
    if not isinstance(raw, list):
        raise ValueError("message content must be a string or a list of content parts")
    text: list[str] = []
    atts: list[Attachment] = []
    for p in raw:
        if not isinstance(p, dict):
            raise ValueError("message content must be a string or a list of content parts")
        typ = p.get("type", "")
        if typ in ("", "text"):
            text.append(p.get("text", "") or "")
        elif typ == "image_url":
            u = p.get("image_url")
            url = u.get("url", "") if isinstance(u, dict) else (u if isinstance(u, str) else "")  # bare string too
            if not url:
                raise ValueError("image_url part needs a url")
            try:
                mime, data = decode_data_uri(url)
            except ValueError as e:
                raise ValueError(f"image_url: {e}") from e
            atts.append(Attachment(f"image-{len(atts) + 1}{_EXT.get(mime, '')}", mime, data))
        elif typ == "file":
            f = p.get("file") or {}
            if not f.get("file_data"):
                if f.get("file_id"):
                    raise ValueError("file_id is not supported: send the file itself in file_data (a data: URI)")
                raise ValueError("file part needs file_data (a data: URI)")
            try:
                mime, data = decode_data_uri(f["file_data"])
            except ValueError as e:
                raise ValueError(f"file: {e}") from e
            atts.append(Attachment(f.get("filename") or f"file-{len(atts) + 1}{_EXT.get(mime, '')}", mime, data))
        elif typ == "input_audio":
            a = p.get("input_audio") or {}
            if not a.get("data"):
                raise ValueError("input_audio part needs data (base64)")
            try:
                data = base64.b64decode(a["data"], validate=True)
            except (binascii.Error, ValueError) as e:
                raise ValueError("input_audio: data is not valid base64") from e
            fmt = (a.get("format") or "wav").strip().lower()
            atts.append(Attachment(f"audio-{len(atts) + 1}.{fmt}", "", data))
        else:
            raise ValueError(f"content part type {typ!r} is not supported (use text, image_url, file or input_audio)")
    return "".join(text), atts


def metadata_from(m: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in m.items()} if isinstance(m, dict) else {}


def content_length(req: StarletteRequest) -> int:
    """The announced body size, 0 when unknown."""
    try:
        return int(req.headers.get("content-length") or 0)
    except ValueError:
        return 0


async def read_upload(upload, limit: int) -> bytes:
    data = await upload.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{upload.filename} is larger than {limit >> 20} MB")
    return data


# ---------------------------------------------------------------------------
# history & conversations
# ---------------------------------------------------------------------------


async def list_history(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    v = req.query_params
    q = HistoryQuery(tenant_id=t.id, kind=v.get("kind", ""), provider=v.get("provider", ""), model=v.get("model", ""),
                     conversation_id=v.get("conversation_id", ""), status=v.get("status", ""),
                     search=v.get("q", ""), cursor=v.get("cursor", ""))
    try:
        q.since_ns, q.until_ns = parse_when_ns(v.get("since", "")), parse_when_ns(v.get("until", ""))
    except ValueError as e:
        return _err(400, str(e))
    if v.get("limit"):
        try:
            q.limit = int(v["limit"])
            if q.limit < 1:
                raise ValueError
        except ValueError:
            return _err(400, "limit must be a positive number")
    try:
        es, nxt = await run(router.list_history, q)
    except AirouterError as e:
        return S._err_response(e)
    preview = not truthy(v.get("full"))
    out = []
    for e in es:
        d = e.to_dict()
        if preview:
            for k in ("prompt", "response", "system"):
                if k in d:
                    d[k] = clip_runes(d[k], PREVIEW_CHARS)
            d.pop("messages", None)
        out.append(d)
    return JSONResponse({"entries": out, "next_cursor": nxt,
                         "saving": router.history_enabled() and not t.no_history, "preview": preview})


async def get_history(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        e = await run(router.get_history, t.id, req.path_params["id"])
    except ErrNotFound:
        return _err(404, "no such history entry")
    except AirouterError as ex:
        return S._err_response(ex)
    return JSONResponse(e.to_dict())


async def delete_history_one(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        n = await run(router.delete_history, t.id, HistoryDelete(ids=[req.path_params["id"]]))
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"deleted": n}) if n else _err(404, "no such history entry")


async def delete_history_many(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    v = req.query_params
    try:
        d = HistoryDelete(conversation_id=v.get("conversation_id", ""), all=truthy(v.get("all")),
                          before_ns=parse_when_ns(v.get("before", "")))
    except ValueError as e:
        return _err(400, str(e))
    try:
        n = await run(router.delete_history, t.id, d)
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"deleted": n})


async def purge_history(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    try:
        body = await req.json()
        days = float(body.get("older_than_days") or 0)
        age = days * 86400
        if body.get("older_than"):
            m = re.fullmatch(r"(\d+(?:\.\d+)?)(s|m|h|d)", str(body["older_than"]).strip())
            if not m:
                raise ValueError
            age = float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    except Exception:  # noqa: BLE001
        return _err(400, 'send {"older_than_days": 90} or {"older_than": "720h"}')
    try:
        n = await run(router.purge_history, age)
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"deleted": n})


async def list_conversations(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        limit = int(req.query_params.get("limit", "0") or 0)
    except ValueError:
        limit = 0
    try:
        cs = await run(router.conversations, t.id, limit)
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"conversations": [c.to_dict() for c in cs]})


async def get_conversation(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    cid = req.path_params["id"]
    try:
        es = await run(router.conversation, t.id, cid)
    except ErrNotFound:
        return _err(404, "no such conversation")
    except AirouterError as e:
        return S._err_response(e)
    title = next((" ".join(e.prompt.split())[:80] + ("…" if len(" ".join(e.prompt.split())) > 80 else "")
                  for e in es if e.prompt), "")
    out: dict[str, Any] = {"conversation_id": cid, "title": title, "entries": [e.to_dict() for e in es]}
    s = await run(router.conversation_summary, t.id, cid)
    if s is not None:
        out["summary"] = s.to_dict()
    return JSONResponse(out)


async def conversation_summary(req: StarletteRequest) -> Response:
    """GET /v1/conversations/{id}/summary: the saved rolling summary, or {"summary": null}."""
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    s = await run(router.conversation_summary, t.id, req.path_params["id"])
    return JSONResponse({"conversation_id": req.path_params["id"], "summary": s.to_dict() if s else None})


async def _optional_object(req: StarletteRequest) -> dict[str, Any]:
    """The JSON object in the body, {} for an empty body."""
    raw = await req.body()
    if not raw.strip():
        return {}
    d = _json.loads(raw)
    if not isinstance(d, dict):
        raise ValueError("expected an object")
    return d


async def summarize_conversation(req: StarletteRequest) -> Response:
    """POST /v1/conversations/{id}/summarize {"keep": 0}: summarize now. ``keep`` = how many of the latest
    turns stay out of the summary (default 0 = summarize everything)."""
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        keep = int((await _optional_object(req)).get("keep") or 0)
    except (ValueError, TypeError):
        return _err(400, 'send {"keep": 0}')
    try:
        s = await run(router.summarize_conversation, t.id, req.path_params["id"], keep)
    except ErrNotFound:
        return _err(404, "nothing to summarize yet: this conversation has no answered messages")
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse(s.to_dict())


async def fork_conversation(req: StarletteRequest) -> Response:
    """POST /v1/conversations/{id}/fork {"new_id": "..."}: start a new conversation that carries this one
    forward as a summary. The old one is left untouched."""
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        new_id = str((await _optional_object(req)).get("new_id") or "") or "c-" + secrets.token_hex(6)
    except ValueError:
        return _err(400, 'send {"new_id": "optional-id"}')
    try:
        s = await run(router.fork_conversation, t.id, req.path_params["id"], new_id)
    except ErrNotFound:
        return _err(404, "nothing to carry forward: this conversation has no answered messages")
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"conversation_id": new_id, "summary": s.to_dict()})


async def delete_conversation(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        n = await run(router.delete_history, t.id, HistoryDelete(conversation_id=req.path_params["id"]))
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"deleted": n}) if n else _err(404, "no such conversation")


# ---------------------------------------------------------------------------
# voices
# ---------------------------------------------------------------------------


async def list_voices(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        vs = await run(router.list_voices, t.id, req.query_params.get("provider", ""), req.query_params.get("search", ""))
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"voices": [v.to_dict() for v in vs]})


async def clone_voice(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        form = await req.form()
    except Exception as e:  # noqa: BLE001
        return _err(400, f"invalid multipart form: {e}")
    labels: dict[str, str] = {}
    lb = (form.get("labels") or "").strip()
    if lb:
        try:
            labels = {str(k): str(v) for k, v in _json.loads(lb).items()}
        except Exception:  # noqa: BLE001
            return _err(400, 'labels must be a JSON object of strings, e.g. {"gender":"female"}')
    samples: list[VoiceSample] = []
    for up in form.getlist("files"):
        if not hasattr(up, "read"):
            continue
        try:
            samples.append(VoiceSample(up.filename or "", await read_upload(up, 13 << 20)))
        except ValueError as e:
            return _err(400, str(e))
    creq = CloneVoiceRequest(
        tenant_id=t.id, name=form.get("name", "") or "", description=form.get("description", "") or "",
        provider=form.get("provider", "") or "", consent_confirmed=truthy(form.get("consent")),
        remove_background_noise=truthy(form.get("remove_background_noise")), labels=labels, samples=samples)
    try:
        v = await run(router.clone_voice, creq)
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse(v.to_dict(), status_code=201)


async def delete_voice(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        await run(router.delete_voice, t.id, req.path_params["id"])
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"deleted": True})


async def share_voice(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    try:
        shared = (await req.json()).get("shared")
        if not isinstance(shared, bool):
            raise ValueError
    except Exception:  # noqa: BLE001
        return _err(400, 'send {"shared": true} or {"shared": false}')
    vid = req.path_params["id"]
    try:
        await run(router.share_voice, DEFAULT_TENANT_ID, vid, shared)
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse({"id": vid, "shared": shared})


# ---------------------------------------------------------------------------
# embeddings (OpenAI-compatible)
# ---------------------------------------------------------------------------


async def embeddings(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        body = await req.json()
    except Exception as e:  # noqa: BLE001
        return _oai_err(400, "bad_request", f"invalid JSON body: {e}")
    if body.get("encoding_format") not in (None, "", "float"):
        return _oai_err(400, "bad_request", 'only encoding_format "float" is supported')
    inp = body.get("input")
    if isinstance(inp, str):
        texts = [inp]
    elif isinstance(inp, list) and all(isinstance(x, str) for x in inp):
        texts = inp
    else:
        return _oai_err(400, "bad_request", '"input" must be a string or a list of strings')
    prov, found = S._resolve_model(router, t.id, body.get("model", ""), CATEGORY_EMBED)
    if not found:
        return _oai_err(404, "model_not_found", f"embedding model {body.get('model')!r} not found")
    hc, hn = history_headers(req)
    ereq = EmbedRequest(tenant_id=t.id, texts=texts, provider=prov, dimensions=int(body.get("dimensions") or 0),
                        max_wait=max_wait_param(req), conversation_id=hc, no_history=hn)
    try:
        resp = await run(router.embed, ereq)
    except AirouterError as e:
        return S._err_response(e, oai_shape=True)
    return JSONResponse({
        "object": "list",
        "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(resp.vectors)],
        "model": resp.model,
        "usage": {"prompt_tokens": resp.tokens, "total_tokens": resp.tokens},
        "airouter": {"provider": resp.provider, "dimensions": resp.dimensions, "own": resp.own,
                     "latency_ms": resp.latency_ms, "attempts": [a.to_dict() for a in resp.attempts]},
    }, headers={"X-AIRouter-Provider": resp.provider, "X-AIRouter-Model": resp.model})


# ---------------------------------------------------------------------------
# overview and tenant cap
# ---------------------------------------------------------------------------


async def overview(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    t, err = S._resolve_tenant(router, req.app.state.admin_token, req)
    if err:
        return err
    try:
        ov = await run(router.tenant_overview, t.id)
    except AirouterError as e:
        return S._err_response(e)
    return JSONResponse(ov.to_dict())


async def update_tenant_cap(req: StarletteRequest) -> Response:
    """PATCH /v1/tenants/{id}: any of daily_request_limit, pool_only_cap, disabled, history."""
    router: Router = req.app.state.router
    try:
        body = await req.json()
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
    except Exception as e:  # noqa: BLE001
        return _err(400, f"invalid JSON body: {e}")
    tid = req.path_params["id"]
    cur = router.store.tenant_by_id(tid)
    if cur is None:
        return _err(404, "no such tenant")
    limit, pool, dis = cur.daily_request_limit, cur.pool_only_cap, cur.disabled
    try:
        if body.get("daily_request_limit") is not None:
            limit = int(body["daily_request_limit"])
        if body.get("pool_only_cap") is not None:
            pool = bool(body["pool_only_cap"])
        if body.get("disabled") is not None:
            dis = bool(body["disabled"])
    except (TypeError, ValueError):
        return _err(400, "daily_request_limit must be a number")
    try:
        if body.get("history") is not None:
            await run(router.set_tenant_history, tid, bool(body["history"]))
        t = await run(router.update_tenant_cap, tid, limit, pool, dis)
    except ErrNotFound:
        return _err(404, "no such tenant")
    except (AirouterError, ValueError) as e:
        return _err(400, str(e)) if isinstance(e, ValueError) else S._err_response(e)
    return JSONResponse(t.to_dict())


def register(routes: list, admin_only) -> None:
    """Append the new routes to ``routes`` (a list of ``starlette.routing.Route``)."""
    from starlette.routing import Route
    routes += [
        Route("/v1/overview", overview, methods=["GET"]),
        Route("/v1/history", list_history, methods=["GET"]),
        Route("/v1/history", delete_history_many, methods=["DELETE"]),
        Route("/v1/history/purge", admin_only(purge_history), methods=["POST"]),
        Route("/v1/history/{id}", get_history, methods=["GET"]),
        Route("/v1/history/{id}", delete_history_one, methods=["DELETE"]),
        Route("/v1/conversations", list_conversations, methods=["GET"]),
        Route("/v1/conversations/{id}", get_conversation, methods=["GET"]),
        Route("/v1/conversations/{id}", delete_conversation, methods=["DELETE"]),
        Route("/v1/conversations/{id}/summary", conversation_summary, methods=["GET"]),
        Route("/v1/conversations/{id}/summarize", summarize_conversation, methods=["POST"]),
        Route("/v1/conversations/{id}/fork", fork_conversation, methods=["POST"]),
        Route("/v1/voices", list_voices, methods=["GET"]),
        Route("/v1/voices/clone", clone_voice, methods=["POST"]),
        Route("/v1/voices/{id}", delete_voice, methods=["DELETE"]),
        Route("/v1/voices/{id}/share", admin_only(share_voice), methods=["POST"]),
        Route("/v1/embeddings", embeddings, methods=["POST"]),
        Route("/v1/tenants/{id}", admin_only(update_tenant_cap), methods=["PATCH"]),
    ]

