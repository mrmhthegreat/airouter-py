"""HTTP routes of the knowledge bases: ``/v1/knowledge*`` and ``/v1/rag/*``."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json as _json
import logging
import os
from typing import Any, Optional

from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse, Response, StreamingResponse

from . import rag
from . import server_common as S
from .rag.base import MAX_FILE_BYTES, _from_dict
from .server_ext import MAX_UPLOAD_BYTES, _err, _optional_object, content_length, run, truthy
from .types import AirouterError

log = logging.getLogger("airouter")
MAX_FILES = 50
MAX_VOICE_BYTES = 25 << 20


def rag_off() -> bool:
    """Whether AIROUTER_RAG turns knowledge bases off. Off means that the rag_* tables are not created and the
    knowledge routes answer 503."""
    return os.environ.get("AIROUTER_RAG", "").strip().lower() in ("off", "0", "false", "no")


def init(app: Any, router: Any) -> None:
    app.state.rag, app.state.rag_error = None, ""
    if rag_off():
        app.state.rag_error = "they are turned off (AIROUTER_RAG=off)"
        return
    try:
        app.state.rag = rag.new(router).configure_from_env()
    except Exception as e:  # noqa: BLE001 - the rest of the server works without them
        app.state.rag_error = str(e)
        log.warning("knowledge bases are off: %s", e)


def _error(e: Exception) -> JSONResponse:
    return _err(e.status, str(e)) if isinstance(e, rag.RagError) else S._err_response(e)


def _route(handler):
    """Resolve the tenant, make sure the knowledge store works and turn errors into HTTP answers."""
    async def wrapper(req: StarletteRequest) -> Response:
        t, err = S._resolve_tenant(req.app.state.router, req.app.state.admin_token, req)
        if err:
            return err
        svc: Optional[rag.Service] = req.app.state.rag
        if svc is None:
            return _err(503, "knowledge bases are not available: " + req.app.state.rag_error)
        try:
            return await handler(req, svc, t.id)
        except (AirouterError, ValueError) as e:
            return _error(e)
    return wrapper


@_route
async def create_kb(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    b = await S._json_object(req)
    try:
        size = int(b.get("chunk_tokens") or 0)
    except (TypeError, ValueError):
        raise ValueError("chunk_tokens must be a whole number") from None
    kb = await run(svc.create_kb, tenant, str(b.get("name") or ""), id=str(b.get("id") or ""),
                   embed_provider=str(b.get("embed_provider") or ""), chunk_tokens=size,
                   local_vectors=bool(b.get("local_vectors")))
    return JSONResponse(kb.to_dict(), status_code=201)


@_route
async def list_kbs(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    return JSONResponse({"knowledge": [k.to_dict() for k in await run(svc.list_kbs, tenant)]})


@_route
async def get_kb(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    return JSONResponse((await run(svc.get_kb, tenant, req.path_params["kb"])).to_dict())


@_route
async def delete_kb(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    await run(svc.delete_kb, tenant, req.path_params["kb"])
    return JSONResponse({"deleted": True})


@_route
async def list_docs(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    return JSONResponse({"documents": [d.to_dict() for d in await run(svc.list_docs, tenant, req.path_params["kb"])]})


@_route
async def delete_doc(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    await run(svc.delete_doc, tenant, req.path_params["kb"], req.path_params["doc"])
    return JSONResponse({"deleted": True})


@_route
async def add_docs(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    """POST /v1/knowledge/{kb}/documents. Send one of:

    * multipart/form-data with files in the field ``files``, and optional fields ``meta`` (a JSON object),
      ``meta.<key>`` (one label each), ``ocr``, ``ocr_language``, ``ocr_provider``, ``url``;
    * JSON ``{"name": "notes.md", "text": "..."}``;
    * JSON ``{"url": "https://..."}`` or ``{"urls": [...]}`` to fetch pages.

    JSON bodies take ``meta``, ``ocr``, ``ocr_language`` and ``ocr_provider`` too.
    """
    kb = req.path_params["kb"]
    if content_length(req) > MAX_UPLOAD_BYTES:
        return _err(413, f"at most {MAX_UPLOAD_BYTES >> 20} MB per request; send the files in several requests")
    files: list[tuple[str, bytes]] = []
    urls: list[str] = []
    if req.headers.get("content-type", "").startswith("multipart/form-data"):
        try:
            form = await req.form()
        except Exception as e:  # noqa: BLE001
            return _err(400, f"invalid multipart form: {e}")
        text = lambda k: v if isinstance(v := form.get(k), str) else ""  # noqa: E731
        meta: Any = {}
        if text("meta"):
            try:
                meta = _json.loads(text("meta"))
            except ValueError:
                meta = None
            if not isinstance(meta, dict):
                return _err(400, 'meta must be a JSON object of text values, like {"department":"hr"}')
        meta.update({k[5:]: v for k, v in form.items() if k.startswith("meta.") and isinstance(v, str)})
        opts = rag.IngestOptions(meta=meta, ocr=text("ocr"), ocr_language=text("ocr_language"),
                                 ocr_provider=text("ocr_provider"))
        urls = [u for u in form.getlist("url") if isinstance(u, str)]
        for up in [*form.getlist("files"), *form.getlist("file")]:
            if hasattr(up, "read"):
                files.append((up.filename or "", await up.read(MAX_FILE_BYTES + 1)))
    else:
        b = await S._json_object(req)
        opts = rag.IngestOptions(meta=b.get("meta") or {}, ocr=str(b.get("ocr") or ""),
                                 ocr_language=str(b.get("ocr_language") or ""), ocr_provider=str(b.get("ocr_provider") or ""))
        many = b.get("urls") or []
        if not isinstance(many, list):
            return _err(400, "urls must be a list of addresses")
        urls = [str(u) for u in ([b["url"]] if b.get("url") else []) + many]
        if not urls:
            files = [(str(b.get("name") or "note.md"), str(b.get("text") or "").encode("utf-8"))]
    total = len(files) + len(urls)
    if total == 0:
        return _err(400, 'send files in the multipart field "files", JSON {"name", "text"}, or JSON {"url"}')
    if total > MAX_FILES:
        return _err(413, f"at most {MAX_FILES} files per request")
    results, ok = [], 0
    jobs = [(u, svc.ingest_url, (tenant, kb, u, opts)) for u in urls]
    jobs += [(n, svc.ingest, (tenant, kb, n, d, opts)) for n, d in files]  # type: ignore[misc]
    for label, fn, args in jobs:
        try:
            res = await run(fn, *args)
        except rag.NotFoundError:  # no such knowledge base: nothing else can work either
            raise
        except AirouterError as e:
            if total == 1:
                raise
            results.append({"file": label, "chunks": 0, "tokens": 0, "error": str(e)})
            continue
        ok += 1
        results.append({"file": label, **res.to_dict()})
    return JSONResponse({"results": results, "added": ok, "failed": total - ok})


@_route
async def reindex_kb(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    b = await _optional_object(req)
    return JSONResponse((await run(svc.reindex, tenant, req.path_params["kb"], str(b.get("embed_provider") or ""))).to_dict())


@_route
async def search_kb(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    q = _from_dict(rag.SearchRequest, await S._json_object(req))
    q.kb = req.path_params["kb"]
    return JSONResponse((await run(svc.search, tenant, q)).to_dict())


@_route
async def rag_query(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    """POST /v1/rag/query: retrieve, then answer with citations. With ``"stream": true`` the answer arrives as
    server-sent events: ``sources`` (the citations, before the model starts), then ``token`` events with the text as
    it is written, then ``done`` with the full result, or ``error``."""
    b = await S._json_object(req)
    q = rag.AskRequest.from_dict(b)
    q.no_history = q.no_history or truthy(req.headers.get("X-AIRouter-No-History"))
    if not b.get("stream"):
        return JSONResponse((await run(svc.ask, tenant, q)).to_dict())
    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()

    def send(event: str, value: Any) -> None:
        loop.call_soon_threadsafe(events.put_nowait, (event, value))

    def work() -> None:
        try:
            res = svc.ask(tenant, q, on_sources=lambda s: send("sources", s.to_dict()),
                          on_token=lambda p: send("token", {"text": p}))
            send("done", res.to_dict())
        except Exception as e:  # noqa: BLE001 - it belongs to the request, not to the worker thread
            send("error", e)

    task = asyncio.create_task(run(work))
    first = await events.get()
    if first[0] == "error":  # nothing was sent yet: an ordinary HTTP error
        await task
        if isinstance(first[1], (AirouterError, ValueError)):
            raise first[1]
        log.error("knowledge query failed", exc_info=first[1])
        return _err(500, "internal error")

    async def body():
        event, value = first
        while True:
            if event == "error":
                value = {"error": str(value)}
            yield f"event: {event}\ndata: {_json.dumps(value, ensure_ascii=False)}\n\n"
            if event in ("done", "error"):
                break
            event, value = await events.get()
        await task

    return StreamingResponse(body(), media_type="text/event-stream",  # keep proxies from holding the words back
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@_route
async def rag_voice(req: StarletteRequest, svc: rag.Service, tenant: str) -> Response:
    """POST /v1/rag/voice (multipart): a spoken question in the field ``audio`` comes back as text and, when a speech
    provider is set up, as audio."""
    if content_length(req) > MAX_UPLOAD_BYTES:
        return _err(413, "the recording is too large")
    try:
        form = await req.form()
    except Exception:  # noqa: BLE001
        return _err(400, 'send multipart form data with the question as the file field "audio"')
    up = form.get("audio")
    if up is None or not hasattr(up, "read"):
        return _err(400, 'the audio file is missing (multipart field "audio")')
    audio = await up.read(MAX_VOICE_BYTES + 1)
    if len(audio) > MAX_VOICE_BYTES:
        return _err(413, f"the recording is larger than {MAX_VOICE_BYTES >> 20} MB")
    v = lambda k: x if isinstance(x := form.get(k), str) else ""  # noqa: E731
    try:
        flt = _json.loads(v("filter")) if v("filter") else {}
    except ValueError:
        flt = None
    if not isinstance(flt, dict):
        return _err(400, 'filter must be a JSON object like {"department":"hr"}')
    num = lambda k: int(v(k)) if v(k).isdecimal() else 0  # noqa: E731
    ask = rag.AskRequest(
        kb=v("kb"), k=num("k"), mode=v("mode"), provider=v("provider"), instructions=v("instructions"),
        conversation_id=v("conversation_id"), history_turns=num("history_turns"), no_history=truthy(v("no_history")),
        rerank=truthy(v("rerank")), verify=truthy(v("verify")), verify_fallback=v("verify_fallback"), filter=flt,
        rewrite=truthy(v("rewrite")) if v("rewrite") else None)
    res = await run(svc.voice, tenant, rag.VoiceRequest(
        audio=audio, filename=up.filename or "", language=v("language"), voice=v("voice"), format=v("format"), ask=ask))
    out = {"question": res.question, **dataclasses.asdict(rag.AskResult()), **res.result.to_dict()}
    out = {k: x for k, x in out.items() if k in res.result.to_dict() or k in ("question", "provider", "model", "id")}
    if res.audio:
        out["audio_base64"] = base64.b64encode(res.audio).decode("ascii")
        out["audio_content_type"] = res.content_type
    if res.speech_error:
        out["speech_error"] = res.speech_error
    return JSONResponse(out)


def register(routes: list) -> None:
    from starlette.routing import Route
    routes += [
        Route("/v1/knowledge", create_kb, methods=["POST"]),
        Route("/v1/knowledge", list_kbs, methods=["GET"]),
        Route("/v1/knowledge/{kb}", get_kb, methods=["GET"]),
        Route("/v1/knowledge/{kb}", delete_kb, methods=["DELETE"]),
        Route("/v1/knowledge/{kb}/documents", add_docs, methods=["POST"]),
        Route("/v1/knowledge/{kb}/documents", list_docs, methods=["GET"]),
        Route("/v1/knowledge/{kb}/documents/{doc}", delete_doc, methods=["DELETE"]),
        Route("/v1/knowledge/{kb}/reindex", reindex_kb, methods=["POST"]),
        Route("/v1/knowledge/{kb}/search", search_kb, methods=["POST"]),
        Route("/v1/rag/query", rag_query, methods=["POST"]),
        Route("/v1/rag/voice", rag_voice, methods=["POST"]),
    ]
