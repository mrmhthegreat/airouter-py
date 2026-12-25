"""Single upstream call — sends one request to one provider.

Builds the right body shape for
OpenAI-compatible vs Ollama, applies JSON-mode and system-role quirks, and
turns non-2xx responses into :class:`~airouter.types.HTTPError`.
"""
from __future__ import annotations

import dataclasses
import json as _json
import time
from typing import Any, Callable, Optional

import requests

from .limiter import BadResponseError
from .ratelimit import parse_retry_after
from .types import AttachmentResult, HTTPError, Message, ProviderConfig, Request, served_by, truncate


MAX_STREAM_LINE = 4 << 20


def _fold_system(msgs: list[Message]) -> list[Message]:
    """Merge system messages into the first user message, for models that reject a dedicated system role."""
    sys: list[str] = []
    rest: list[Message] = []
    for m in msgs:
        if m.role == "system":
            sys.append(m.content)
        else:
            rest.append(m)
    if not sys:
        return msgs
    for i, m in enumerate(rest):
        if m.role == "user":  # copy: never mutate the caller's message (it is reused on failover)
            rest[i] = dataclasses.replace(m, content="\n\n".join(sys) + "\n\n" + m.content)
            break
    return rest


def is_openai(p: ProviderConfig) -> bool:
    """True when the provider is OpenAI's own API."""
    return served_by(p.base_url, "api.openai.com")


def openai_fixed_temperature(p: ProviderConfig) -> bool:
    """OpenAI's reasoning models (o1, o3, o4, gpt-5 and gpt-6 families) only accept the default
    temperature and answer HTTP 400 when one is sent."""
    return is_openai(p) and p.model.lower().startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))


def _stream_lines(resp: requests.Response):
    """Lines of a streamed body as they arrive, whatever size the pieces come in."""
    chunked = bool(getattr(resp.raw, "chunked", False))
    buf = b""
    # With chunked encoding every piece is handed over as it arrives. Without it, reading more than a
    # byte at a time would hold words back until the block is full.
    for piece in resp.iter_content(chunk_size=None if chunked else 1):
        buf += piece
        if b"\n" not in piece:
            if len(buf) > MAX_STREAM_LINE:
                raise requests.exceptions.ChunkedEncodingError("a line of the stream is too long")
            continue
        *lines, buf = buf.split(b"\n")
        yield from lines
    if buf:
        yield buf


def read_stream(resp: requests.Response, ollama: bool, emit: Callable[[str], None],
                deadline: float = float("inf")) -> tuple[str, int, Optional[Exception]]:
    """Read a streamed chat answer and hand each piece of text to ``emit`` as it arrives.

    Understands server-sent events from OpenAI-compatible providers (``data: {...}`` ending with
    ``data: [DONE]``) and the line-delimited JSON of Ollama. Returns the whole text, the token count (an
    estimate of 4 characters per token when the provider reports none) and an error or ``None``.
    """
    parts: list[str] = []
    tokens = 0
    plain: list[bytes] = []  # a provider that ignores "stream": true answers with one ordinary JSON body
    first = True

    def result(err: Optional[Exception] = None):
        text = "".join(parts)
        return text, tokens or len(text) // 4, err

    try:
        for raw in _stream_lines(resp):
            if time.monotonic() > deadline:
                return result(requests.exceptions.ReadTimeout("the answer took too long (timed out)"))
            line = raw.strip()
            if not line:
                continue
            if first:
                first = False
                if not ollama and line.startswith(b"{"):
                    plain.append(raw)
                    continue
            if plain:
                plain.append(raw)
                continue
            if line.startswith(b":"):
                continue
            if not ollama:
                if not line.startswith(b"data:"):
                    continue
                line = line[5:].strip()
                if line == b"[DONE]":
                    break
            try:
                d = _json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("error"):
                e = d["error"]
                return result(BadResponseError(f"provider stream error: {e.get('message', '') if isinstance(e, dict) else e}"))
            if ollama:
                piece = (d.get("message") or {}).get("content") or ""
            else:
                tokens = int((d.get("usage") or {}).get("total_tokens") or 0) or tokens
                choices = d.get("choices") or []
                piece = ((choices[0].get("delta") or {}).get("content") or "") if choices else ""
            if piece:
                parts.append(piece)
                emit(piece)
            if ollama and d.get("done"):
                tokens = int(d.get("prompt_eval_count") or 0) + int(d.get("eval_count") or 0)
                break
    except requests.RequestException as e:
        return result(e)
    if plain:
        data = b"\n".join(plain)
        try:
            d = _json.loads(data)
            text = d["choices"][0]["message"].get("content") or ""
        except (ValueError, LookupError, TypeError, AttributeError):
            return "", 0, BadResponseError(f"bad response: {truncate(data.decode('utf-8', 'replace'), 160)}")
        if text:
            emit(text)
        return text, int((d.get("usage") or {}).get("total_tokens") or 0), None
    return result()


def call_provider(r, p: ProviderConfig, msgs: list[Message], req: Request, aset=None):
    """Send one request to one provider and return ``(text, tokens, headers, handled, error)``.

    ``r`` is the :class:`~airouter.router.Router`; we use it for its session and
    ``attempt_timeout``. ``handled`` lists what happened to each attachment (empty without any).
    """
    # Gemma-style provider: no response_format, so ask for JSON in words.
    if req.json and p.kind != "ollama" and not p.use_json_mode():
        msgs = list(msgs)
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].role == "user":
                msgs[i] = dataclasses.replace(
                    msgs[i], content=msgs[i].content + "\n\nReturn ONLY valid JSON. No markdown fences, no commentary.")
                break
    if not p.use_system_role():
        msgs = _fold_system(msgs)

    # Attachments: encode for this provider. Without any, messages go out exactly as before.
    wire: Any = None
    handled: list[AttachmentResult] = []
    if aset is not None and aset.has():
        from .attach_encode import any_files, call_gemini_chat, encode_attachments, ollama_wire, openai_wire
        from .caps import is_gemini_provider
        ws, handled = encode_attachments(r, p, msgs, aset, req.attach_mode, r.now())
        if is_gemini_provider(p) and any_files(ws):
            text, tokens, hdr, err = call_gemini_chat(r, p, ws, req)
            return text, tokens, hdr, handled, err
        wire = ollama_wire(ws) if p.kind == "ollama" else openai_wire(ws)
    if wire is None:
        wire = [{"role": m.role, "content": m.content} for m in msgs]

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if p.resolve_key():
        headers["Authorization"] = f"Bearer {p.resolve_key()}"

    if p.kind == "ollama":
        url = p.base_url + "/api/chat"
        opts: dict[str, Any] = {"num_ctx": 8192}
        if req.temperature is not None:
            opts["temperature"] = req.temperature
        if req.max_tokens > 0:
            opts["num_predict"] = req.max_tokens
        body: dict[str, Any] = {"model": p.model, "messages": wire,
                                "stream": False, "options": opts}
        if req.json:
            body["format"] = "json"
    else:
        url = p.base_url + "/chat/completions"
        body = {"model": p.model, "messages": wire}
        if req.temperature is not None and not openai_fixed_temperature(p):
            body["temperature"] = req.temperature
        if req.max_tokens > 0:
            # max_tokens is deprecated at OpenAI, and its reasoning models reject it
            body["max_completion_tokens" if is_openai(p) else "max_tokens"] = req.max_tokens
        if req.json and p.use_json_mode():
            body["response_format"] = {"type": "json_object"}

    stream = req.on_token is not None
    if stream:
        body["stream"] = True
        if p.kind != "ollama" and is_openai(p):
            body["stream_options"] = {"include_usage": True}

    try:  # a body that is cut off halfway raises here too: an outage, not a bad answer
        resp = r.session.post(url, json=body, headers=headers, timeout=r.attempt_timeout, stream=stream)
        resp_headers = dict(resp.headers)
        if stream and resp.status_code // 100 == 2:
            with resp:
                text, tokens, err = read_stream(resp, p.kind == "ollama", req.on_token,
                                                time.monotonic() + r.attempt_timeout)
            return text, tokens, resp_headers, handled, err
        data = resp.content
    except requests.RequestException as e:
        return "", 0, None, handled, e

    if resp.status_code // 100 != 2:
        ra = parse_retry_after(resp.headers.get("Retry-After", ""), r.now())
        return "", 0, resp_headers, handled, HTTPError(
            code=resp.status_code,
            body=data.decode("utf-8", errors="replace"),
            retry_after=ra,
            headers=resp_headers,
        )

    try:
        payload = _json.loads(data)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except ValueError:
        return "", 0, resp_headers, handled, BadResponseError(f"bad response: {truncate(data.decode('utf-8', 'replace'), 160)}")

    if p.kind == "ollama":
        msg = (payload.get("message") or {}).get("content") or ""
        tokens = int(payload.get("prompt_eval_count") or 0) + int(payload.get("eval_count") or 0)
        return msg, tokens, resp_headers, handled, None

    choices = payload.get("choices") or []
    if not choices:
        return "", 0, resp_headers, handled, BadResponseError(f"bad response: {truncate(data.decode('utf-8', 'replace'), 160)}")
    content = (choices[0].get("message") or {}).get("content") or ""
    usage = payload.get("usage") or {}
    tokens = int(usage.get("total_tokens") or 0)
    return content, tokens, resp_headers, handled, None


__all__ = ["call_provider"]
