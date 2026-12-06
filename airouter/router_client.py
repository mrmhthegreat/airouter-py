"""Single upstream call — sends one request to one provider.

Python port of ``pkg/router/client.go``. Builds the right body shape for
OpenAI-compatible vs Ollama, applies JSON-mode and system-role quirks, and
turns non-2xx responses into :class:`~airouter.types.HTTPError`.
"""
from __future__ import annotations

import dataclasses
import json as _json
from typing import Any

import requests

from .limiter import BadResponseError
from .ratelimit import parse_retry_after
from .types import AttachmentResult, HTTPError, Message, ProviderConfig, Request, truncate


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
    return "api.openai.com" in p.base_url


def openai_fixed_temperature(p: ProviderConfig) -> bool:
    """OpenAI's reasoning models (o1, o3, o4, gpt-5 families) only accept the default
    temperature and answer HTTP 400 when one is sent."""
    return is_openai(p) and p.model.lower().startswith(("o1", "o3", "o4", "gpt-5"))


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

    try:
        resp = r.session.post(url, json=body, headers=headers, timeout=r.attempt_timeout)
    except requests.RequestException as e:
        return "", 0, None, handled, e

    resp_headers = dict(resp.headers)
    data = resp.content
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
    except ValueError:
        return "", 0, resp_headers, handled, BadResponseError(f"bad response: {truncate(data.decode('utf-8', 'replace'), 160)}")

    if p.kind == "ollama":
        msg = (payload.get("message") or {}).get("content", "")
        tokens = int(payload.get("prompt_eval_count", 0)) + int(payload.get("eval_count", 0))
        return msg, tokens, resp_headers, handled, None

    choices = payload.get("choices") or []
    if not choices:
        return "", 0, resp_headers, handled, BadResponseError(f"bad response: {truncate(data.decode('utf-8', 'replace'), 160)}")
    content = (choices[0].get("message") or {}).get("content", "")
    usage = payload.get("usage") or {}
    tokens = int(usage.get("total_tokens", 0))
    return content, tokens, resp_headers, handled, None


__all__ = ["call_provider"]
