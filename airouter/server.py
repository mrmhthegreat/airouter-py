"""HTTP API for airouter, built on Starlette. Exposes:

* Native API (richer: attempts, provider, latency):

  - ``POST /v1/generate`` — generate text (or JSON)
  - ``POST /v1/speak``    — text → audio (WAV bytes back, or JSON envelope)
  - ``POST /v1/transcribe`` — audio → text (multipart in, JSON out)
  - ``GET  /v1/usage``    — usage + live provider status
  - ``GET  /v1/whoami``   — who am I

* OpenAI-compatible surface (point any OpenAI SDK / editor plugin at
  ``http://HOST/v1`` with an airouter key and it just works):

  - ``POST /v1/chat/completions`` (stream=true is buffered streaming)
  - ``GET  /v1/models``
  - ``POST /v1/audio/speech``
  - ``POST /v1/audio/transcriptions``
  - ``POST /v1/embeddings``

* Knowledge bases: ``/v1/knowledge*`` and ``/v1/rag/*`` (see ``server_rag``).

* Tenant self-service at ``/v1/me/*``.
* Admin endpoints (``Authorization: Bearer <admin token>``).
* Public endpoints: ``GET /`` (web UI), ``GET /healthz``,
  ``GET /v1/presets``, ``GET /v1/presets/free-pool``.

Auth: tenant endpoints take ``Authorization: Bearer air_...``. Admin
endpoints take ``Authorization: Bearer <admin token>`` (set via
``AIROUTER_ADMIN_TOKEN``). If the admin token is empty, admin endpoints
return 403 — use the CLI instead.
"""
from __future__ import annotations

import base64
import dataclasses
import json as _json
import secrets
import time
from pathlib import Path
from typing import Any, Optional

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from . import preset as _preset
from . import router as _router
from . import types as _types
from .caps import default_caps
from .router import Router
from .router_status import status as _status
from .types import (
    CATEGORY_TEXT,
    CATEGORY_TTS,
    DEFAULT_TENANT_ID,
    AirouterError,
    AllFailedError,
    BadRequestError,
    ErrBadRequest,
    ErrConflict,
    ErrNoProviders,
    ErrNotFound,
    ErrTenantDisabled,
    ErrTimeout,
    ErrUnauthorized,
    ErrUnknownTenant,
    ExhaustedError,
    ErrConsentRequired,
    ErrVoiceCloneNotAllowed,
    ErrVoiceNotFound,
    Message,
    NoCapableProviderError,
    ProviderConfig,
    Request,
    SpeakRequest,
    TenantLimitError,
    TranscribeRequest,
)

MAX_AUDIO_BYTES = 32 << 20  # one recording sent for transcription
AUDIO_TOO_BIG = "the audio file is larger than 32 MB; split it or send a compressed format"

_HERE = Path(__file__).resolve().parent
_WEB_DIR = _HERE / "web"
_INDEX_HTML = _WEB_DIR / "index.html"


# ---------------------------------------------------------------------------
# Error mapping (single place that decides HTTP status codes)
# ---------------------------------------------------------------------------


def _map_err(err: Exception) -> tuple[int, str, dict[str, Any]]:
    """Map a router error to ``(HTTP status, OpenAI-style error type, extra fields)``."""
    if isinstance(err, NoCapableProviderError):
        return 400, "no_capable_model", {"needs": err.needs, "reasons": err.reasons}
    if isinstance(err, ExhaustedError):
        return 503, "providers_busy", {
            "retry_after_seconds": int(err.retry_after) + 1,
            "reasons": err.reasons,
        }
    if isinstance(err, TenantLimitError):
        return 429, "rate_limit", {"retry_after_seconds": int(err.retry_after) + 1}
    if isinstance(err, ErrConflict):
        return 409, "conflict", {}
    if isinstance(err, BadRequestError):
        return 400, "bad_request", {"attempts": [a.to_dict() for a in err.attempts]} if err.attempts else {}
    if isinstance(err, ErrBadRequest):
        return 400, "bad_request", {}
    if isinstance(err, AllFailedError):
        return 502, "upstream_error", {"attempts": [a.to_dict() for a in err.attempts]}
    if isinstance(err, ErrTimeout):
        return 504, "timeout", {}
    if isinstance(err, ErrNoProviders):
        return 503, "no_providers", {}
    if isinstance(err, (ErrUnauthorized, ErrUnknownTenant)):
        return 401, "unauthorized", {}
    if isinstance(err, ErrTenantDisabled):
        return 403, "forbidden", {}
    if isinstance(err, ErrVoiceNotFound):
        return 404, "voice_not_found", {}
    if isinstance(err, ErrConsentRequired):
        return 400, "consent_required", {}
    if isinstance(err, ErrVoiceCloneNotAllowed):
        return 403, "forbidden", {}
    if isinstance(err, ErrNotFound):
        return 404, "not_found", {}
    if isinstance(err, ValueError):  # input that did not pass validation
        return 400, "bad_request", {}
    return 500, "internal_error", {}


def _err_response(err: Exception, *, oai_shape: bool = False) -> JSONResponse:
    code, typ, extra = _map_err(err)
    headers = {}
    ra = extra.get("retry_after_seconds")
    if ra and ra > 0:
        headers["Retry-After"] = str(ra)
    if oai_shape:
        body: dict[str, Any] = {
            "error": {"message": str(err), "type": typ, "code": code, "param": None}
        }
        if extra:
            body["airouter"] = extra
    else:
        body = {"error": str(err)}
        body.update(extra)
    return JSONResponse(body, status_code=code, headers=headers)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bearer(req: StarletteRequest) -> str:
    h = req.headers.get("Authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return (req.headers.get("X-API-Key") or "").strip()


def _is_admin(router: Router, admin_token: str, req: StarletteRequest) -> bool:
    tok = _bearer(req)
    return bool(admin_token) and bool(tok) and secrets.compare_digest(tok, admin_token)


def _resolve_tenant(router: Router, admin_token: str, req: StarletteRequest):
    """Resolve the caller: a tenant key, or the admin token acting as X-Tenant-ID."""
    if _is_admin(router, admin_token, req):
        id = req.headers.get("X-Tenant-ID") or req.query_params.get("tenant") or DEFAULT_TENANT_ID
        t = router.store.tenant_by_id(id)
        if t is None:
            return None, _err_response(_types.ErrUnknownTenant())
        return t, None
    key = _bearer(req)
    if not key:
        return None, JSONResponse({"error": "missing api key (Authorization: Bearer <key>)"}, status_code=401)
    try:
        t = router.authenticate(key)
    except AirouterError as e:
        return None, _err_response(e)
    return t, None


# ---------------------------------------------------------------------------
# Native API handlers
# ---------------------------------------------------------------------------


async def _generate_from_form(req: StarletteRequest) -> Request:
    """POST /v1/generate sent as multipart/form-data: simple fields plus files (``files`` or ``file``)."""
    from . import server_ext as X
    form = await req.form()
    f = lambda k: (form.get(k) or "")  # noqa: E731
    r = Request(prompt=f("prompt"), system=f("system"), provider=f("provider"), strategy=f("strategy"),
                attach_mode=f("attach_mode"), conversation_id=f("conversation_id"),
                json=X.truthy(f("json")), no_history=X.truthy(f("no_history")))
    r.context_mode = f("context_mode")
    for key in ("max_tokens", "history_turns", "context_chars"):
        if f(key):
            try:
                setattr(r, key, int(f(key)))
            except ValueError:
                raise ValueError(f"{key} must be a number") from None
    if f("temperature"):
        try:
            r.temperature = float(f("temperature"))
        except ValueError:
            raise ValueError("temperature must be a number") from None
    if f("metadata").strip():
        try:
            r.metadata = X.metadata_from(_json.loads(f("metadata")))
        except ValueError:
            raise ValueError('metadata must be a JSON object of strings, e.g. {"user":"42"}') from None
    if f("messages").strip():
        try:
            r.messages = [Message(m.get("role", "user"), m.get("content", "")) for m in _json.loads(f("messages"))]
        except (ValueError, AttributeError):
            raise ValueError('messages must be a JSON list of {"role","content"}') from None
    for field in ("files", "file"):
        for up in form.getlist(field):
            if hasattr(up, "read"):
                r.attachments.append(_types.Attachment(up.filename or "", up.headers.get("content-type", ""),
                                                       await X.read_upload(up, 21 << 20)))
    return r


async def _generate(req: StarletteRequest) -> Response:
    from . import server_ext as X
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    if req.headers.get("content-type", "").startswith("multipart/form-data"):
        try:
            rreq = await _generate_from_form(req)
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"error": str(e) if isinstance(e, ValueError) else f"invalid multipart form: {e}"}, status_code=400)
    else:
        try:
            body = await req.json()
            rreq = Request(
                system=body.get("system", ""),
                prompt=body.get("prompt", ""),
                messages=[Message(role=m.get("role", "user"), content=m.get("content", ""),
                                  attachments=[_types.Attachment.from_dict(a) for a in m.get("attachments", [])])
                          for m in body.get("messages", [])],
                json=bool(body.get("json", False)),
                max_tokens=int(body.get("max_tokens", 0) or 0),
                temperature=body.get("temperature"),
                provider=body.get("provider", ""),
                strategy=body.get("strategy", ""),
                category=body.get("category", ""),
                attachments=[_types.Attachment.from_dict(a) for a in body.get("attachments", [])],
                attach_mode=body.get("attach_mode", ""),
                conversation_id=body.get("conversation_id", ""),
                history_turns=int(body.get("history_turns", 0) or 0),
                context_mode=body.get("context_mode", "") or "",
                context_chars=int(body.get("context_chars", 0) or 0),
                no_history=bool(body.get("no_history", False)),
                metadata=X.metadata_from(body.get("metadata")),
            )
        except (ValueError, TypeError, AttributeError) as e:
            return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    hc, hn = X.history_headers(req)
    rreq.conversation_id, rreq.no_history = X.first_non_empty(rreq.conversation_id, hc), rreq.no_history or hn
    rreq.tenant_id = t.id  # callers can't spoof another tenant
    rreq.max_wait = X.max_wait_param(req)
    try:
        resp = await run_in_threadpool(router.generate, rreq)
    except AirouterError as e:
        return _err_response(e)
    headers = {"X-AIRouter-Provider": resp.provider, "X-AIRouter-Model": resp.model}
    if resp.id:
        headers["X-AIRouter-ID"] = resp.id
    fmt = req.query_params.get("format", "")
    accept = req.headers.get("Accept", "")
    if fmt == "text" or "text/plain" in accept:
        return PlainTextResponse(resp.text, headers=headers)
    return JSONResponse(resp.to_dict(), headers=headers)


async def _usage(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    try:
        rep = await run_in_threadpool(router.usage, t.id, req.query_params.get("day", ""))
    except AirouterError as e:
        return _err_response(e)
    provs = _status(router, t.id)
    if not _is_admin(router, admin_token, req):
        # shared models belong to the operator: no key fingerprint, no upstream address
        provs = [s if s.tenant_id else dataclasses.replace(s, base_url="", key_hint="") for s in provs]
    return JSONResponse({
        "usage": rep.to_dict(),
        "providers": [s.to_dict() for s in provs],
        "server_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })


async def _whoami(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    role = "tenant"
    if _is_admin(router, admin_token, req):
        role = "admin"
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    return JSONResponse({"role": role, "tenant": t.to_dict()})


# ---------------------------------------------------------------------------
# Speak / Transcribe
# ---------------------------------------------------------------------------


async def _speak(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    from . import server_ext as X
    hc, hn = X.history_headers(req)
    vs = body.get("voice_settings")
    sreq = SpeakRequest(
        tenant_id=t.id,
        text=body.get("text", ""),
        voice=body.get("voice", ""),
        format=body.get("format", ""),
        language=body.get("language", ""),
        provider=body.get("provider", ""),
        model=body.get("model", "") or "",
        voice_settings=_types.VoiceSettings.from_dict(vs) if isinstance(vs, dict) else None,
        conversation_id=X.first_non_empty(body.get("conversation_id", ""), hc),
        no_history=bool(body.get("no_history", False)) or hn,
        max_wait=X.max_wait_param(req),
    )
    try:
        resp = await run_in_threadpool(router.speak, sreq)
    except AirouterError as e:
        return _err_response(e)
    wants_json = req.query_params.get("format") == "json" or "application/json" in req.headers.get("Accept", "")
    if wants_json:
        out = resp.to_dict(include_audio_b64=True)
        out["audio_base64"] = base64.b64encode(resp.audio).decode("ascii")
        return JSONResponse(out, headers={
            "X-AIRouter-Provider": resp.provider,
            "X-AIRouter-Model": resp.model,
        })
    return Response(resp.audio, media_type=resp.content_type, headers={
        "X-AIRouter-Provider": resp.provider,
        "X-AIRouter-Model": resp.model,
        "X-AIRouter-Voice": resp.voice,
    })


async def _transcribe(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    from . import server_ext as X
    # A larger file is refused: cutting it short would return half a transcript without saying so.
    if X.content_length(req) > MAX_AUDIO_BYTES + (1 << 20):  # plus room for the form fields
        return JSONResponse({"error": AUDIO_TOO_BIG}, status_code=413)
    try:
        form = await req.form()
    except Exception as e:
        return JSONResponse({"error": f"invalid multipart form: {e}"}, status_code=400)
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return JSONResponse({"error": "missing 'file' field in multipart form"}, status_code=400)
    hc, hn = X.history_headers(req)
    audio = await upload.read(MAX_AUDIO_BYTES + 1)
    if len(audio) > MAX_AUDIO_BYTES:
        return JSONResponse({"error": AUDIO_TOO_BIG}, status_code=413)
    treq = TranscribeRequest(
        tenant_id=t.id,
        audio=audio,
        filename=upload.filename or "audio.bin",
        language=form.get("language", "") or "",
        prompt=form.get("prompt", "") or "",
        provider=form.get("provider", "") or "",
        conversation_id=X.first_non_empty(form.get("conversation_id", "") or "", hc),
        no_history=X.truthy(form.get("no_history")) or hn,
        max_wait=X.max_wait_param(req),
    )
    try:
        resp = await run_in_threadpool(router.transcribe, treq)
    except AirouterError as e:
        return _err_response(e)
    fmt = req.query_params.get("format", "")
    accept = req.headers.get("Accept", "")
    if fmt == "text" or "text/plain" in accept:
        return PlainTextResponse(resp.text, headers={
            "X-AIRouter-Provider": resp.provider,
            "X-AIRouter-Model": resp.model,
        })
    return JSONResponse(resp.to_dict(), headers={
        "X-AIRouter-Provider": resp.provider,
        "X-AIRouter-Model": resp.model,
    })


# ---------------------------------------------------------------------------
# OpenAI-compatible API
# ---------------------------------------------------------------------------


def _resolve_model(router: Router, tenant_id: str, model: str, category: str) -> tuple[str, bool]:
    """Map an OpenAI ``model`` string to a provider name to pin."""
    m = (model or "").strip().lower()
    if m in ("", "auto", "airouter", "default"):
        return "", True
    for st in _status(router, tenant_id):
        cat = st.category or CATEGORY_TEXT
        if cat == category and (st.name == model or st.model == model):
            return st.name, True
    return "", False


async def _chat_completions(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    try:
        body = await req.json()
        if not isinstance(body, dict):
            raise ValueError("expected an object")
    except Exception as e:
        return _err_response(ValueError(f"invalid JSON body: {e}"), oai_shape=True)
    if body.get("tools") or body.get("functions"):
        return JSONResponse({
            "error": {"message": "tool / function calling is not supported by airouter yet; send plain chat messages",
                      "type": "bad_request", "code": 400, "param": None}
        }, status_code=400)
    from . import server_ext as X
    messages: list[Message] = []
    try:
        for m in body.get("messages", []):
            text, atts = X.parse_content(m.get("content"))
            role = m.get("role", "user")
            if role == "developer":
                role = "system"
            if role not in ("system", "user", "assistant"):
                return JSONResponse({
                    "error": {"message": f"message role {role!r} is not supported",
                              "type": "bad_request", "code": 400, "param": None}
                }, status_code=400)
            messages.append(Message(role=role, content=text, attachments=atts))
    except ValueError as e:
        return JSONResponse({"error": {"message": str(e), "type": "bad_request", "code": 400, "param": None}},
                            status_code=400)
    response_format = body.get("response_format") or {}
    want_json = response_format.get("type") in ("json_object", "json_schema")
    try:
        rreq = Request(
            tenant_id=t.id,
            messages=messages,
            temperature=body.get("temperature"),
            max_tokens=int(body.get("max_tokens", 0) or body.get("max_completion_tokens", 0) or 0),
            json=want_json,
            history_turns=int(body.get("history_turns", 0) or 0),
            context_mode=body.get("context_mode", "") or "",
            context_chars=int(body.get("context_chars", 0) or 0),
        )
    except (TypeError, ValueError) as e:
        return _err_response(ValueError(f"invalid JSON body: {e}"), oai_shape=True)
    hc, hn = X.history_headers(req)
    rreq.conversation_id = X.first_non_empty(body.get("conversation_id", "") or "", hc)
    rreq.no_history = bool(body.get("no_history", False)) or hn
    rreq.attach_mode = body.get("attach_mode", "") or ""
    rreq.metadata = X.metadata_from(body.get("metadata"))
    prov, found = _resolve_model(router, t.id, body.get("model", ""), CATEGORY_TEXT)
    if not found:
        return JSONResponse({
            "error": {"message": f"model {body.get('model')!r} not found; use \"auto\" or see GET /v1/models",
                      "type": "model_not_found", "code": 404, "param": None}
        }, status_code=404)
    rreq.provider = prov
    try:
        resp = await run_in_threadpool(router.generate, rreq)
    except AirouterError as e:
        return _err_response(e, oai_shape=True)
    content = resp.text
    if want_json and resp.json is not None:
        content = _json.dumps(resp.json)
    chat_id = "chatcmpl-air-" + secrets.token_hex(12)
    created = int(time.time())
    headers = {"X-AIRouter-Provider": resp.provider, "X-AIRouter-Model": resp.model}
    if resp.id:
        headers["X-AIRouter-ID"] = resp.id
    if not body.get("stream", False):
        return JSONResponse({
            "id": chat_id, "object": "chat.completion", "created": created, "model": resp.model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": resp.tokens},
            "airouter": {"provider": resp.provider, "latency_ms": resp.latency_ms,
                         "attempts": [a.to_dict() for a in resp.attempts], "id": resp.id,
                         "attachments": [a.to_dict() for a in resp.attachments],
                         "context": resp.context.to_dict() if resp.context else None},
        }, headers=headers)

    # Buffered streaming: airouter needs the whole answer to fail over safely,
    # so chunks are sent after it completes.
    async def stream():
        def chunk(delta: dict, finish):
            payload = {
                "id": chat_id, "object": "chat.completion.chunk", "created": created, "model": resp.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            return f"data: {_json.dumps(payload)}\n\n"
        yield chunk({"role": "assistant", "content": ""}, None)
        # Split into ~48-rune pieces.
        s = content
        while s:
            cut = min(48, len(s))
            yield chunk({"content": s[:cut]}, None)
            s = s[cut:]
        yield chunk({}, "stop")
        yield "data: [DONE]\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


async def _models(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    now = int(time.time())
    data: list[dict] = [{"id": "auto", "object": "model", "created": now, "owned_by": "airouter"}]
    seen = {"auto"}
    for st in _status(router, t.id):
        if (st.category and st.category != CATEGORY_TEXT) or st.model in seen:
            continue
        seen.add(st.model)
        owner = st.preset or st.kind
        data.append({"id": st.model, "object": "model", "created": now, "owned_by": owner})
    return JSONResponse({"object": "list", "data": data})


async def _audio_speech(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    admin_token: str = req.app.state.admin_token
    t, err = _resolve_tenant(router, admin_token, req)
    if err:
        return err
    try:
        body = await req.json()
    except Exception as e:
        return _err_response(ValueError(f"invalid JSON body: {e}"), oai_shape=True)
    prov, found = _resolve_model(router, t.id, body.get("model", ""), CATEGORY_TTS)
    if not found:
        return JSONResponse({
            "error": {"message": f"tts model {body.get('model')!r} not found",
                      "type": "model_not_found", "code": 404, "param": None}
        }, status_code=404)
    sreq = SpeakRequest(
        tenant_id=t.id, text=body.get("input", ""), voice=body.get("voice", ""),
        format=body.get("response_format", ""), provider=prov,
    )
    try:
        resp = await run_in_threadpool(router.speak, sreq)
    except AirouterError as e:
        return _err_response(e, oai_shape=True)
    return Response(resp.audio, media_type=resp.content_type, headers={
        "X-AIRouter-Provider": resp.provider,
        "X-AIRouter-Model": resp.model,
    })


# ---------------------------------------------------------------------------
# Admin endpoints
# ---------------------------------------------------------------------------


def _admin_only(handler):
    async def wrapper(req: StarletteRequest) -> Response:
        router: Router = req.app.state.router
        admin_token: str = req.app.state.admin_token
        if not admin_token:
            return JSONResponse({"error": "admin API disabled: start the server with AIROUTER_ADMIN_TOKEN set"},
                                status_code=403)
        if not _is_admin(router, admin_token, req):
            return JSONResponse({"error": "admin token required"}, status_code=401)
        return await handler(req)
    return wrapper


@_admin_only
async def _list_providers(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    return JSONResponse([s.to_dict() for s in _status(router, "")])


async def _json_object(req: StarletteRequest) -> dict[str, Any]:
    """The JSON object in the request body; ``ValueError`` (HTTP 400) when it is something else."""
    try:
        body = await req.json()
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"invalid JSON body: {e}") from None
    if not isinstance(body, dict):
        raise ValueError("invalid JSON body: expected an object")
    return body


@_admin_only
async def _save_provider(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    try:
        p = ProviderConfig.from_dict(await _json_object(req))
        if not p.name and p.model:  # the web form leaves the name out
            p.name = f"{p.preset or 'custom'}-{p.model}"
        if p.api_key:
            p.api_key_env = ""  # a key that was pasted wins over an environment variable
        others = [q for q in router.store.list_providers() if q.tenant_id == p.tenant_id]
        if any(q.name == p.name.strip() and q.id != p.id for q in others):
            return JSONResponse({"error": f'a model named "{p.name}" already exists in the shared pool; '
                                          "change its key instead, or pick another name"}, status_code=409)
        if p.id and not p.api_key and not p.api_key_env:  # an update must not wipe the stored key
            for q in others:
                if q.id == p.id:
                    p.api_key, p.api_key_env = q.api_key, q.api_key_env
        router.save_provider(p)
    except (AirouterError, ValueError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(p.to_dict(include_key=False), status_code=201)


@_admin_only
async def _delete_provider(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    try:
        id = int(req.path_params["id"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        router.delete_provider(id)
    except AirouterError as e:
        return _err_response(e)
    return JSONResponse({"deleted": True})


def _limits_from(body: dict[str, Any]) -> "_router.TenantLimits":
    out = {}
    for k in ("rpm", "rpd", "tpm", "workers", "priority"):
        v = body.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
            raise ValueError('send numbers, for example {"rpm":30,"rpd":1000,"tpm":0,"workers":2,"priority":10}')
        out[k] = v
    return _router.TenantLimits(**out)


@_admin_only
async def _catalog_add_shared(req: StarletteRequest) -> Response:
    """POST /v1/providers/catalog: add catalog models of one provider to the SHARED pool with a pasted key."""
    router: Router = req.app.state.router
    try:
        body = await _json_object(req)
        added, skipped = await run_in_threadpool(
            router.add_shared_catalog, str(body.get("preset") or ""), str(body.get("api_key") or ""),
            [str(m) for m in body.get("models") or []])
    except (AirouterError, ValueError) as e:
        return _err_response(e)
    return JSONResponse({"added": added, "skipped": skipped})


@_admin_only
async def _toggle_provider(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    try:
        id = int(req.path_params["id"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "bad id"}, status_code=400)
    action = req.path_params.get("action", "")
    if action in ("enable", "disable"):
        try:
            router.set_disabled(id, action == "disable")
        except AirouterError as e:
            return _err_response(e)
        return JSONResponse({"id": id, "disabled": action == "disable"})
    if action == "key":
        try:
            body = await req.json()
        except Exception as e:
            return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
        try:
            router.set_provider_key(id, body.get("api_key", ""))
        except (AirouterError, ValueError) as e:
            return _err_response(e)
        return JSONResponse({"id": id, "key_stored": True})
    if action == "reset":
        try:
            router.clear_pause(id)
        except AirouterError as e:
            return _err_response(e)
        return JSONResponse({"id": id, "paused": False})
    if action == "limits":
        try:
            router.update_provider_limits(id, _limits_from(await _json_object(req)))
        except (AirouterError, ValueError) as e:
            return _err_response(e)
        return JSONResponse({"id": id, "ok": True})
    if action == "caps":
        try:
            body = await req.json()
            if body.get("auto"):
                router.reset_provider_caps(id)
            else:
                router.set_provider_caps(id, body.get("caps") or [])
        except (AirouterError, ValueError, AttributeError):
            return JSONResponse({"error": 'send {"caps":["vision","pdf"]}, {"caps":[]} for text only, or {"auto":true}'},
                                status_code=400)
        return JSONResponse({"id": id, "ok": True})
    if action == "discover":
        try:
            caps, src = await run_in_threadpool(router.discover_caps, id, req.query_params.get("force") == "1")
        except AirouterError as e:
            return _err_response(e)
        return JSONResponse({"id": id, "caps": caps, "caps_source": src})
    return JSONResponse({"error": "use /v1/providers/{id}/enable, /disable, /reset, /key, /limits, /caps or /discover"}, status_code=400)


@_admin_only
async def _list_tenants(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    return JSONResponse([t.to_dict() for t in router.store.list_tenants()])


@_admin_only
async def _create_tenant(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    from .types import Tenant
    try:  # forms send the limit as text ("5")
        limit = int(body.get("daily_request_limit") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"error": "daily_request_limit must be a whole number (0 = no limit)"}, status_code=400)
    try:
        t, key = router.create_tenant(Tenant(
            id=str(body.get("id") or ""), name=str(body.get("name") or ""), tz=str(body.get("tz") or "UTC"),
            daily_request_limit=limit, pool_only_cap=bool(body.get("pool_only_cap", False)),
            disabled=bool(body.get("disabled", False))))
    except (AirouterError, ValueError) as e:
        return _err_response(e)
    return JSONResponse({"tenant": t.to_dict(), "api_key": key,
                         "note": "store this key now — it is not shown again"}, status_code=201)


@_admin_only
async def _rotate_tenant_key(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    tid = req.path_params.get("id", "")
    try:
        key = router.rotate_tenant_key(tid)
    except AirouterError as e:
        return _err_response(e)
    return JSONResponse({"tenant": tid, "api_key": key,
                         "note": "the old key no longer works; store this one now — it is not shown again"})


@_admin_only
async def _bootstrap(req: StarletteRequest) -> Response:
    router: Router = req.app.state.router
    overwrite = req.query_params.get("overwrite") in ("1", "true")
    only_preset = req.query_params.get("preset", "")
    category_param = req.query_params.get("category", "")
    if category_param == "":
        categories = None
    elif category_param == "all":
        categories = []
    else:
        categories = [c.strip() for c in category_param.split(",") if c.strip()]
        if "all" in categories:
            categories = []
    store_keys = req.query_params.get("store_keys") in ("1", "true")
    try:
        added, skipped = router.bootstrap_providers_opts(_router.BootstrapOptions(
            overwrite=overwrite, preset=only_preset, categories=categories, store_keys=store_keys,
        ))
    except (AirouterError, ValueError) as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    label = "text (default)" if categories is None else ("all" if not categories else ",".join(categories))
    return JSONResponse({
        "added": added,
        "skipped": skipped,
        "verified": _preset.catalog_verified_on(),
        "categories_used": label,
        "available_categories": _preset.CATEGORIES,
        "summary": _preset.catalog_summary(),
        "next_step": "set the env vars named in skipped[] to import those providers too",
    })


# ---------------------------------------------------------------------------
# /v1/me/* — tenant self-service
# ---------------------------------------------------------------------------


def _me_err(err: Exception) -> JSONResponse:
    """Errors on /v1/me/*: anything that is not not-found or an auth problem is the caller's mistake (400).
    A bad request is never reported as a server error."""
    if isinstance(err, ErrNotFound):
        code = 404
    elif isinstance(err, ErrConflict):
        code = 409
    elif isinstance(err, (ErrUnauthorized, ErrUnknownTenant)):
        code = 401
    else:
        code = 400
    return JSONResponse({"error": str(err)}, status_code=code)


def _me(handler):
    async def wrapper(req: StarletteRequest) -> Response:
        router: Router = req.app.state.router
        admin_token: str = req.app.state.admin_token
        t, err = _resolve_tenant(router, admin_token, req)
        if err:
            return err
        return await handler(req, t)
    return wrapper


@_me
async def _me_get(req: StarletteRequest, t) -> Response:
    return JSONResponse({"role": "tenant", "tenant": t.to_dict()})


@_me
async def _me_patch(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    try:
        u = router.update_tenant_profile(t.id, body.get("name", ""), body.get("tz", ""))
        if body.get("history") is not None:  # false = do not save my requests and responses
            router.set_tenant_history(t.id, bool(body["history"]))
            u.no_history = not bool(body["history"])
    except (AirouterError, ValueError) as e:
        return _me_err(e)
    return JSONResponse({"role": "tenant", "tenant": u.to_dict()})


@_me
async def _me_rotate_key(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        key = router.rotate_tenant_key(t.id)
    except AirouterError as e:
        return _me_err(e)
    return JSONResponse({"tenant": t.id, "api_key": key,
                         "note": "the old key no longer works; store this one now, it is not shown again"})


@_me
async def _me_usage(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        rep = router.usage(t.id, req.query_params.get("day", ""))
    except AirouterError as e:
        return _me_err(e)
    own, shared = router.list_tenant_providers(t.id)
    return JSONResponse({
        "tenant": t.id,
        "usage": rep.to_dict(),
        "own": [s.to_dict() for s in own],
        "shared": shared,
    })


@_me
async def _me_bootstrap(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    keys = body.get("keys", {}) or {}
    if not keys:
        return JSONResponse({"error": 'send your own keys: {"keys":{"GROQ_API_KEY":"gsk_..."}}'}, status_code=400)
    try:
        added, skipped = router.bootstrap_providers_opts(_router.BootstrapOptions(
            overwrite=body.get("overwrite", False), preset=body.get("preset", ""),
            tenant_id=t.id, keys=keys, no_env=True,
        ))
    except (AirouterError, ValueError) as e:
        return _me_err(e)
    return JSONResponse({"tenant": t.id, "added": added, "skipped": skipped})


@_me
async def _me_list(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    own, shared = router.list_tenant_providers(t.id)
    return JSONResponse({"tenant": t.id, "own": [s.to_dict() for s in own], "shared": shared})


@_me
async def _me_add(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:  # the tenant rules (e.g. no api_key_env) are applied by the router
        p = ProviderConfig.from_dict(await _json_object(req))
    except ValueError as e:
        return _me_err(e)
    try:
        out = router.add_tenant_provider(t.id, p)
    except (AirouterError, ValueError) as e:
        return _me_err(e)
    return JSONResponse(out.to_dict(include_key=False), status_code=201)


@_me
async def _me_action(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        id = int(req.path_params["id"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "bad id"}, status_code=400)
    action = req.path_params.get("action", "")
    try:
        if action == "enable":
            router.set_tenant_provider_disabled(t.id, id, False)
        elif action == "disable":
            router.set_tenant_provider_disabled(t.id, id, True)
        elif action == "reset":
            router.reset_tenant_provider(t.id, id)
        elif action == "key":
            body = await req.json()
            router.set_tenant_provider_key(t.id, id, body.get("api_key", ""))
        elif action == "limits":
            router.update_tenant_limits(t.id, id, _limits_from(await _json_object(req)))
        elif action == "caps":
            body = await req.json()
            if body.get("auto"):
                router.reset_tenant_provider_caps(t.id, id)
            else:
                router.set_tenant_provider_caps(t.id, id, body.get("caps") or [])
        elif action == "discover":
            caps, src = await run_in_threadpool(router.discover_tenant_caps, t.id, id, req.query_params.get("force") == "1")
            return JSONResponse({"id": id, "caps": caps, "caps_source": src})
        else:
            return JSONResponse({"error": "use enable, disable, reset, key, limits, caps or discover"}, status_code=404)
    except (AirouterError, ValueError) as e:
        return _me_err(e)
    return JSONResponse({"id": id, "ok": True})


@_me
async def _me_delete(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        id = int(req.path_params["id"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        router.delete_tenant_provider(t.id, id)
    except AirouterError as e:
        return _me_err(e)
    return JSONResponse({"deleted": True})


@_me
async def _me_catalog(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    own, _ = router.list_tenant_providers(t.id)
    have = {f"{p.base_url.rstrip('/') }|{p.model}" for p in own}
    models: list[dict] = []
    provs: list[dict] = []
    seen: set[str] = set()
    only = req.query_params.get("preset", "")  # "" = every provider
    for m in _preset.FREE_POOL:
        if only and m.preset != only:
            continue
        def_ = _preset.DEFINITIONS.get(m.preset)
        if def_ is None or def_.kind == "ollama":
            continue
        url = def_.base_url.rstrip("/")
        caps, src = default_caps(def_.base_url, m.model, m.category)
        models.append({
            "preset": m.preset, "model": m.model, "category": m.category,
            "rpm": m.rpm, "rpd": m.rpd, "tpm": m.tpm,
            "notes": m.notes, "verified_on": m.verified_on,
            "added": f"{url}|{m.model}" in have,
            **({"caps": caps, "caps_source": src} if caps else {}),
        })
        if m.preset not in seen:
            seen.add(m.preset)
            provs.append({
                "preset": m.preset, "kind": def_.kind, "key_env": def_.api_key_env,
                "needs_key": def_.kind != "ollama",
            })
    provs.sort(key=lambda d: d["preset"])
    return JSONResponse({"providers": provs, "models": models, "verified_on": _preset.catalog_verified_on(),
                         "custom_urls": router.allows_custom_base_url()})


@_me
async def _me_catalog_add(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    try:
        added, skipped, err = router.add_tenant_catalog(
            t.id, body.get("preset", ""), (body.get("api_key") or "").strip(), body.get("models", []) or [],
        )
    except (AirouterError, ValueError) as e:
        return _me_err(e)
    if err is not None:
        return _me_err(err)
    return JSONResponse({"added": added, "skipped": skipped})


@_me
async def _me_ollama(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        ms = await run_in_threadpool(router.ollama_models)
    except Exception as e:
        return JSONResponse({"available": False, "error": str(e), "models": []})
    return JSONResponse({"available": True, "models": ms})


@_me
async def _me_ollama_add(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    added, skipped = router.add_tenant_ollama(t.id, body.get("models", []) or [])
    return JSONResponse({"added": added, "skipped": skipped})


@_me
async def _me_import(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    # Accept {"providers":[...]} (the export format), a bare [...] list, or one provider object.
    try:
        body = await req.json()
    except Exception as e:
        return JSONResponse({"error": f"invalid JSON body: {e}"}, status_code=400)
    items = body
    if isinstance(body, dict):
        items = body.get("providers") or ([body] if body.get("preset") or body.get("model") else [])
    if not items or not isinstance(items, list):
        return JSONResponse({"error": 'expected {"providers":[ ... ]}, a list of providers, or one provider such as '
                                      '{"preset":"groq","model":"openai/gpt-oss-20b","api_key":"..."}'}, status_code=400)
    try:
        configs = [ProviderConfig.from_dict(p) for p in items]
    except ValueError as e:
        return JSONResponse({"error": f"invalid provider list: {e}"}, status_code=400)
    added, failed = router.import_tenant_providers(t.id, configs)
    return JSONResponse({"added": added, "failed": failed})


@_me
async def _me_export(req: StarletteRequest, t) -> Response:
    router: Router = req.app.state.router
    out = [p.to_dict(include_key=False) for p in router.export_tenant_providers(t.id)]
    return JSONResponse({"providers": out}, headers={
        "Content-Disposition": f'attachment; filename="airouter-providers-{t.id}.json"',
    })


# ---------------------------------------------------------------------------
# Public endpoints
# ---------------------------------------------------------------------------


async def _healthz(req: StarletteRequest) -> Response:
    return JSONResponse({"status": "ok"})


async def _presets(req: StarletteRequest) -> Response:
    out = {}
    for k, v in _preset.DEFINITIONS.items():
        # These field names are part of the public API (Kind, BaseURL, ...).
        out[k] = {
            "Kind": v.kind, "BaseURL": v.base_url, "APIKeyEnv": v.api_key_env,
            "ResetTZ": v.reset_tz, "JSONMode": v.json_mode, "SystemRole": v.system_role,
            "Category": v.category,
        }
    return JSONResponse(out)


async def _free_pool(req: StarletteRequest) -> Response:
    cat_param = req.query_params.get("category", "")
    categories: Optional[list[str]] = None
    if cat_param and cat_param != "all":
        categories = [c.strip() for c in cat_param.split(",") if c.strip()]
    return JSONResponse({
        "models": [m.to_dict() for m in _preset.free_pool_by_category(categories)],
        "verified_on": _preset.catalog_verified_on(),
        "summary": _preset.catalog_summary(),
        "categories": _preset.CATEGORIES,
    })


async def _ui(req: StarletteRequest) -> Response:
    try:
        html = _INDEX_HTML.read_text(encoding="utf-8")
    except FileNotFoundError:
        html = "<html><body><h1>airouter</h1><p>web UI not installed</p></body></html>"
    return Response(html, media_type="text/html; charset=utf-8", headers={
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
    })


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def new_handler(router: Router, admin_token: str = "", cors: str = "") -> Starlette:
    """Build the Starlette app. Mount inside your own program via ``app.router.mount("/airouter", app)`` if needed."""
    routes = [
        Route("/", _ui, methods=["GET"]),
        Route("/healthz", _healthz, methods=["GET"]),
        Route("/v1/presets", _presets, methods=["GET"]),
        Route("/v1/presets/free-pool", _free_pool, methods=["GET"]),

        # Native API
        Route("/v1/generate", _generate, methods=["POST"]),
        Route("/v1/speak", _speak, methods=["POST"]),
        Route("/v1/transcribe", _transcribe, methods=["POST"]),
        Route("/v1/audio/transcriptions", _transcribe, methods=["POST"]),
        Route("/v1/usage", _usage, methods=["GET"]),
        Route("/v1/whoami", _whoami, methods=["GET"]),

        # OpenAI-compatible surface
        Route("/v1/chat/completions", _chat_completions, methods=["POST"]),
        Route("/v1/models", _models, methods=["GET"]),
        Route("/v1/audio/speech", _audio_speech, methods=["POST"]),

        # Admin
        Route("/v1/providers", _list_providers, methods=["GET"]),
        Route("/v1/providers", _save_provider, methods=["POST"]),
        Route("/v1/providers/catalog", _catalog_add_shared, methods=["POST"]),
        Route("/v1/providers/{id}", _delete_provider, methods=["DELETE"]),
        Route("/v1/providers/{id}/{action}", _toggle_provider, methods=["POST"]),
        Route("/v1/bootstrap", _bootstrap, methods=["POST"]),
        Route("/v1/tenants", _list_tenants, methods=["GET"]),
        Route("/v1/tenants", _create_tenant, methods=["POST"]),
        Route("/v1/tenants/{id}/rotate-key", _rotate_tenant_key, methods=["POST"]),

        # /v1/me/*
        Route("/v1/me", _me_get, methods=["GET"]),
        Route("/v1/me", _me_patch, methods=["PATCH"]),
        Route("/v1/me/rotate-key", _me_rotate_key, methods=["POST"]),
        Route("/v1/me/usage", _me_usage, methods=["GET"]),
        Route("/v1/me/bootstrap", _me_bootstrap, methods=["POST"]),
        Route("/v1/me/providers", _me_list, methods=["GET"]),
        Route("/v1/me/providers", _me_add, methods=["POST"]),
        Route("/v1/me/providers/{id}/{action}", _me_action, methods=["POST"]),
        Route("/v1/me/providers/{id}", _me_delete, methods=["DELETE"]),
        Route("/v1/me/catalog", _me_catalog, methods=["GET"]),
        Route("/v1/me/catalog/add", _me_catalog_add, methods=["POST"]),
        Route("/v1/me/ollama", _me_ollama, methods=["GET"]),
        Route("/v1/me/ollama/add", _me_ollama_add, methods=["POST"]),
        Route("/v1/me/import", _me_import, methods=["POST"]),
        Route("/v1/me/export", _me_export, methods=["GET"]),
    ]
    from . import server_ext as _ext
    _ext.register(routes, _admin_only)
    from . import server_rag as _rag
    _rag.register(routes)
    middleware = []
    if cors:
        origins = [o.strip() for o in cors.split(",") if o.strip()]
        middleware.append(Middleware(
            CORSMiddleware, allow_origins=origins,
            allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Tenant-ID", "X-Conversation-ID",
                           "X-AIRouter-No-History"],
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            expose_headers=["X-AIRouter-Provider", "X-AIRouter-Model", "X-AIRouter-Voice", "X-AIRouter-ID",
                            "Retry-After"],
        ))
    app = Starlette(routes=routes, middleware=middleware)
    app.state.router = router
    app.state.admin_token = admin_token
    _rag.init(app, router)
    return app


__all__ = ["new_handler"]
