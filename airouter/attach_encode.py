"""Encode messages + attachments in each provider's wire format.

Python port of ``pkg/router/attach_encode.go``.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import requests

from .attach import MAX_TOTAL_TEXT_CHARS, AttachSet, text_block
from .caps import native_audio_format, plan_for
from .limiter import BadResponseError
from .ratelimit import parse_retry_after
from .types import (
    ATTACH_AUDIO,
    ATTACH_IMAGE,
    ATTACH_PDF,
    HANDLED_TEXT,
    AttachmentResult,
    BadRequestError,
    HTTPError,
    Message,
    ProviderConfig,
    Request,
    truncate,
)

if TYPE_CHECKING:  # pragma: no cover
    from .router import Router


@dataclass
class NativeFile:
    """A file sent to the model as itself (not as text)."""

    kind: str
    mime: str
    name: str
    data: bytes


@dataclass
class WireMsg:
    """A message ready to be written in any provider's format."""

    role: str
    text: str
    files: list[NativeFile] = field(default_factory=list)


def any_files(ws: list[WireMsg]) -> bool:
    return any(w.files for w in ws)


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def encode_attachments(r: "Router", p: ProviderConfig, msgs: list[Message], s: AttachSet, mode: str,
                       now: float) -> tuple[list[WireMsg], list[AttachmentResult]]:
    """Turn messages and their attachments into wire messages for one model, following ``plan_for``.
    Files read as text are put in front of the user's own words (documents first, then the question)."""
    plans, _text_pdfs, why, ok = plan_for(r, p, s, mode, now)
    if not ok:
        raise BadRequestError(f"{p.name} cannot take these attachments: {why}")
    by_item = {id(pl.it): pl.handling for pl in plans}
    out = [WireMsg(role=m.role, text=m.content) for m in msgs]
    budget = [MAX_TOTAL_TEXT_CHARS]
    results: list[AttachmentResult] = []
    prefix: dict[int, str] = {}
    for it in s.items:
        handling = by_item[id(it)]
        res = AttachmentResult(filename=it.name, kind=it.kind, mime_type=it.mime, size=len(it.att.data),
                               sha256=it.sha, handling=handling)
        if handling == HANDLED_TEXT:
            try:
                text, note = it.read_text(budget)
            except Exception as e:  # noqa: BLE001
                raise BadRequestError(f"cannot read {it.name!r}: {e}") from e
            prefix[it.msg] = prefix.get(it.msg, "") + text_block(it.name, text, note)
            res.chars, res.note = len(text), note
        else:  # native
            f = NativeFile(kind=it.kind, mime=it.mime, name=it.name, data=it.att.data)
            if it.kind == ATTACH_AUDIO and not native_audio_format(it.mime):
                try:
                    f.data, f.mime = it.audio_as_mp3(), "audio/mpeg"
                except Exception as e:  # noqa: BLE001
                    raise BadRequestError(f"cannot convert {it.name!r} to mp3: {e}") from e
            out[it.msg].files.append(f)
        results.append(res)
    for mi, pre in prefix.items():
        out[mi].text = pre.lstrip("\n") + "\n\n" + out[mi].text
    return out, results


def openai_wire(ws: list[WireMsg]) -> list[dict[str, Any]]:
    """OpenAI's chat format: a plain string when there are no files, content parts when there are."""
    out: list[dict[str, Any]] = []
    for w in ws:
        if not w.files:
            out.append({"role": w.role, "content": w.text})
            continue
        parts: list[dict[str, Any]] = []
        if w.text.strip():
            parts.append({"type": "text", "text": w.text})
        for f in w.files:
            if f.kind == ATTACH_IMAGE:
                parts.append({"type": "image_url", "image_url": {"url": f"data:{f.mime};base64,{b64(f.data)}"}})
            elif f.kind == ATTACH_PDF:
                parts.append({"type": "file", "file": {"filename": f.name,
                                                        "file_data": "data:application/pdf;base64," + b64(f.data)}})
            elif f.kind == ATTACH_AUDIO:
                fmt = "mp3" if f.mime == "audio/mpeg" else "wav"
                parts.append({"type": "input_audio", "input_audio": {"data": b64(f.data), "format": fmt}})
        out.append({"role": w.role, "content": parts})
    return out


def ollama_wire(ws: list[WireMsg]) -> list[dict[str, Any]]:
    """Ollama's chat format (images as plain base64)."""
    out: list[dict[str, Any]] = []
    for w in ws:
        m: dict[str, Any] = {"role": w.role, "content": w.text}
        imgs = [b64(f.data) for f in w.files if f.kind == ATTACH_IMAGE]
        if imgs:
            m["images"] = imgs
        out.append(m)
    return out


def call_gemini_chat(r: "Router", p: ProviderConfig, ws: list[WireMsg], req: Request):
    """Gemini's own generateContent API, which takes images, PDFs and audio inline.
    (Plain text still goes through the OpenAI-compatible route.)

    Returns ``(text, tokens, headers, handled_unused, error)`` like ``call_provider``.
    """
    contents: list[dict[str, Any]] = []
    system: list[str] = []
    for w in ws:
        if w.role == "system":
            system.append(w.text)
            continue
        parts: list[dict[str, Any]] = []
        if w.text.strip():
            parts.append({"text": w.text})
        for f in w.files:
            parts.append({"inlineData": {"mimeType": f.mime, "data": b64(f.data)}})
        contents.append({"role": "model" if w.role == "assistant" else "user", "parts": parts})
    body: dict[str, Any] = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    gen: dict[str, Any] = {}
    if req.temperature is not None:
        gen["temperature"] = req.temperature
    if req.max_tokens > 0:
        gen["maxOutputTokens"] = req.max_tokens
    if req.json:
        gen["responseMimeType"] = "application/json"
    if gen:
        body["generationConfig"] = gen
    base = p.base_url.rstrip("/")
    if base.endswith("/openai"):
        base = base[: -len("/openai")]
    headers = {"Content-Type": "application/json"}
    if p.resolve_key():
        headers["x-goog-api-key"] = p.resolve_key()
    try:
        resp = r.session.post(f"{base}/models/{p.model}:generateContent", json=body, headers=headers,
                              timeout=r.attempt_timeout)
    except requests.RequestException as e:
        return "", 0, None, e
    hdr = dict(resp.headers)
    if resp.status_code // 100 != 2:
        ra = parse_retry_after(resp.headers.get("Retry-After", ""), r.now())
        return "", 0, hdr, HTTPError(code=resp.status_code, body=resp.text[:16384], retry_after=ra, headers=hdr)
    try:
        d = resp.json()
    except ValueError:
        return "", 0, hdr, BadResponseError("bad Gemini response: " + truncate(resp.text, 200))
    block = (d.get("promptFeedback") or {}).get("blockReason")
    if block:
        return "", 0, hdr, HTTPError(code=400, body="Gemini blocked the request: " + block)
    text = ""
    cands = d.get("candidates") or []
    if cands:
        text = "".join(pt.get("text", "") for pt in ((cands[0].get("content") or {}).get("parts") or []))
    if not text.strip():
        return "", 0, hdr, BadResponseError("Gemini returned no text")
    return text, int((d.get("usageMetadata") or {}).get("totalTokenCount", 0)), hdr, None
