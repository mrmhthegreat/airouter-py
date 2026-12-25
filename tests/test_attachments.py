"""Attachments: detection, routing by capability, text fallback, refusal learning, wire formats."""
from __future__ import annotations

import base64
import io
import zipfile
from pathlib import Path

import pytest

from airouter import attach as _attach
from airouter import caps as _caps
from airouter.attach_encode import WireMsg, NativeFile, call_gemini_chat, openai_wire, ollama_wire
from airouter.types import (
    Attachment, BadRequestError, Message, NoCapableProviderError, ProviderConfig, Request,
)
from conftest import add_provider

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml",
                   '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    return buf.getvalue()


# ---- detection & limits ----------------------------------------------------

@pytest.mark.parametrize("data,kind,mime", [
    (PNG, "image", "image/png"),
    (b"\xff\xd8\xff\xe0abc", "image", "image/jpeg"),
    (b"GIF89a....", "image", "image/gif"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image", "image/webp"),
    (b"%PDF-1.7 ...", "pdf", "application/pdf"),
    (b"RIFF\x00\x00\x00\x00WAVEfmt ", "audio", "audio/wav"),
    (b"ID3\x03\x00", "audio", "audio/mpeg"),
    (b"OggS\x00", "audio", "audio/ogg"),
    (b"just some text", "text", "text/plain"),
])
def test_detect_kind(data, kind, mime):
    assert _attach.detect_kind(Attachment("f", "", data))[:2] == (kind, mime)


def test_detect_kind_uses_bytes_not_declared_mime_or_name():
    assert _attach.detect_kind(Attachment("notes.txt", "text/plain", PNG))[0] == "image"


@pytest.mark.parametrize("a,msg", [
    (Attachment("e", "", b""), "empty"),
    (Attachment("b", "", b"ab\x00cd"), "binary"),
    (Attachment("x.xlsx", "", b"PK\x03\x04" + b"0" * 20), "zip-based"),
])
def test_detect_kind_rejects(a, msg):
    with pytest.raises(BadRequestError, match=msg):
        _attach.detect_kind(a)


def test_limits():
    att = Attachment("a.txt", "", b"x")
    with pytest.raises(BadRequestError, match="at most 10"):
        _attach.new_attach_set([Message("user", "q", [att] * 11)])
    with pytest.raises(BadRequestError, match="only allowed on user"):
        _attach.new_attach_set([Message("assistant", "q", [att])])
    with pytest.raises(BadRequestError, match="larger than 20 MB"):
        _attach.new_attach_set([Message("user", "q", [Attachment("big", "", b"x" * ((20 << 20) + 1))])])


def test_text_is_truncated_to_limit_with_note():
    s = _attach.new_attach_set([Message("user", "q", [Attachment("a.txt", "", ("x" * 250_000).encode())])])
    text, note = s.items[0].read_text()
    assert len(text) == 200_000 and note == "truncated to 200000 characters"


def test_decode_text_handles_bom_and_latin1():
    assert _attach.decode_text(b"\xef\xbb\xbfhi") == "hi"
    assert _attach.decode_text(b"caf\xe9") == "café"


def test_docx_text():
    assert _attach.docx_text(_docx("Hello world")) == "Hello world"


# ---- routing ---------------------------------------------------------------

def test_image_goes_to_vision_model_only(make_router, mock, mock2):
    r = make_router()
    add_provider(r, mock, "textonly", priority=1)               # best priority but cannot see
    add_provider(r, mock2, "seer", priority=50, caps=["vision"])
    mock2.reply = "a cat"
    resp = r.generate(Request(prompt="what is this", attachments=[Attachment("c.png", "", PNG)]))
    assert resp.provider == "seer" and resp.text == "a cat" and not mock.requests
    parts = mock2.requests[0]["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "what is this"}
    assert parts[1]["type"] == "image_url" and parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    a = resp.attachments[0]
    assert (a.kind, a.handling, a.filename, a.size) == ("image", "native", "c.png", len(PNG)) and len(a.sha256) == 64


def test_no_vision_model_raises_no_capable(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    with pytest.raises(NoCapableProviderError) as ei:
        r.generate(Request(prompt="x", attachments=[Attachment("c.png", "", PNG)]))
    assert ei.value.needs == ["vision"] and "no vision capability" in ei.value.reasons["p1"]
    assert not mock.requests


def test_text_and_docx_are_read_as_text_for_any_model(make_router, mock):
    r = make_router()
    add_provider(r, mock)  # text-only model
    resp = r.generate(Request(prompt="summarize", attachments=[
        Attachment("notes.txt", "", b"alpha beta"), Attachment("doc.docx", "", _docx("gamma delta"))]))
    sent = mock.requests[0]["messages"][0]["content"]
    assert isinstance(sent, str) and sent.endswith("summarize")
    assert "--- Attached file: notes.txt ---\nalpha beta\n--- End of notes.txt ---" in sent
    assert "gamma delta" in sent and sent.index("alpha") < sent.index("summarize")  # documents first
    assert [(a.handling, a.chars) for a in resp.attachments] == [("text", 10), ("text", 11)]


def test_pdf_text_fallback_and_native(make_router, mock, mock2, monkeypatch):
    monkeypatch.setattr(_attach, "pdf_to_text", lambda data: "PDF BODY")
    monkeypatch.setattr(_attach, "pdf_text_available", lambda: True)
    monkeypatch.setattr(_caps, "pdf_text_available", lambda: True)
    pdf = Attachment("r.pdf", "", b"%PDF-1.4 x")
    r = make_router()
    add_provider(r, mock, "plain", priority=1)
    resp = r.generate(Request(prompt="read", attachments=[pdf]))
    assert resp.attachments[0].handling == "text" and "PDF BODY" in mock.requests[0]["messages"][0]["content"]

    # a pdf-capable model is preferred (takes the file natively) even at lower priority
    add_provider(r, mock2, "native", priority=99, caps=["pdf"])
    resp = r.generate(Request(prompt="read", attachments=[pdf]))
    assert resp.provider == "native" and resp.attachments[0].handling == "native"
    part = mock2.requests[0]["messages"][0]["content"][1]
    assert part["type"] == "file" and part["file"]["file_data"].startswith("data:application/pdf;base64,")


def test_attach_mode_native_never_converts(make_router, mock, monkeypatch):
    monkeypatch.setattr(_caps, "pdf_text_available", lambda: True)
    r = make_router()
    add_provider(r, mock)
    with pytest.raises(NoCapableProviderError) as ei:
        r.generate(Request(prompt="x", attach_mode="native", attachments=[Attachment("r.pdf", "", b"%PDF-1")]))
    assert ei.value.needs == ["pdf"]


def test_no_pdf_tooling_and_no_pdf_cap(make_router, mock, monkeypatch):
    monkeypatch.setattr(_caps, "pdf_text_available", lambda: False)
    r = make_router()
    add_provider(r, mock)
    with pytest.raises(NoCapableProviderError, match="pdf"):
        r.generate(Request(prompt="x", attachments=[Attachment("r.pdf", "", b"%PDF-1")]))


def test_model_refusal_is_learned_and_next_model_is_used(make_router, mock, mock2):
    mock.handler = lambda path, body: (400, {"error": {"message": "this model does not support image input"}})
    r = make_router()
    add_provider(r, mock, "liar", priority=1, caps=["vision"])
    add_provider(r, mock2, "real", priority=2, caps=["vision"])
    img = Attachment("c.png", "", PNG)
    resp = r.generate(Request(prompt="see", attachments=[img]))
    assert resp.provider == "real"
    assert [(a.provider, a.kind, a.status) for a in resp.attempts] == [("liar", "unsupported_input", 400)]
    n = len(mock.requests)
    r.generate(Request(prompt="again", attachments=[img]))  # ruled out for hours: not asked again
    assert len(mock.requests) == n


def test_refusal_detector_needs_both_topic_and_negative():
    h = lambda code, body: _caps.attachment_refusal(__import__("airouter").HTTPError(code, body))
    assert h(400, "Model does not support image input")
    assert h(422, "multimodal content is not allowed")
    assert not h(400, "temperature must be between 0 and 2")
    assert not h(400, "this image is corrupt")      # topic word but no "unsupported" phrase
    assert not h(500, "does not support image input")


def test_manual_caps_beat_guess_and_reset_restores_it(make_router, mock):
    r = make_router()
    p = add_provider(r, mock, model="gpt-4o-mini")
    assert _caps.effective_caps(next(x for x in r.store.list_providers() if x.id == p.id)) == (["vision"], "guessed")
    r.set_provider_caps(p.id, ["audio"])
    q = next(x for x in r.store.list_providers() if x.id == p.id)
    assert (q.caps, q.caps_source) == (["audio"], "manual")
    r.set_provider_caps(p.id, [])  # manual "text only"
    assert _caps.effective_caps(next(x for x in r.store.list_providers() if x.id == p.id)) == ([], "manual")
    r.reset_provider_caps(p.id)
    assert _caps.effective_caps(next(x for x in r.store.list_providers() if x.id == p.id))[1] == "guessed"
    with pytest.raises(BadRequestError):
        r.set_provider_caps(p.id, ["telepathy"])


@pytest.mark.parametrize("model,cat,expect", [
    ("llama-4-scout-17b", "", ["vision"]), ("qwen2.5-vl-7b", "", ["vision"]), ("gemma-3-27b-it", "", ["vision"]),
    ("gemma-3-1b-it", "", []), ("llama-3.3-70b", "", []), ("text-embedding-3", "", []),
    ("whisper-large-v3", "stt", []), ("gpt-4o-audio-preview", "", ["audio", "vision"]),
])
def test_guess_caps(model, cat, expect):
    assert _caps.guess_caps(model, cat) == expect


def test_gemini_preset_caps():
    p = ProviderConfig(base_url="https://generativelanguage.googleapis.com/v1beta/openai", model="gemini-2.5-flash")
    assert _caps.effective_caps(p) == (["audio", "pdf", "vision"], "preset")
    p.model = "gemini-embedding-001"
    assert _caps.effective_caps(p)[0] == []


def test_ollama_discovery_saves_caps(make_router, mock):
    mock.handler = lambda path, body: (200, {"capabilities": ["completion", "vision"]}) if path == "/api/show" else (200, None)
    r = make_router()
    p = ProviderConfig(name="ol", kind="ollama", base_url=mock.url, model="llava"); p.validate(); r.save_provider(p)
    caps, src = r.discover_caps(p.id)
    assert (caps, src) == (["vision"], "discovered")
    q = next(x for x in r.store.list_providers() if x.id == p.id)
    assert (q.caps, q.caps_source) == (["vision"], "discovered")


# ---- wire formats ----------------------------------------------------------

def test_wire_formats():
    f = NativeFile("image", "image/png", "c.png", b"IMG")
    out = openai_wire([WireMsg("user", "hi", [f]), WireMsg("assistant", "plain")])
    assert out[1] == {"role": "assistant", "content": "plain"}
    assert out[0]["content"][1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(b"IMG").decode()
    assert ollama_wire([WireMsg("user", "hi", [f])])[0]["images"] == [base64.b64encode(b"IMG").decode()]
    aud = openai_wire([WireMsg("user", "", [NativeFile("audio", "audio/mpeg", "a.mp3", b"A")])])[0]["content"]
    assert aud == [{"type": "input_audio", "input_audio": {"data": "QQ==", "format": "mp3"}}]


def test_gemini_chat_body_and_parse():
    class Resp:
        status_code = 200
        headers: dict = {}
        text = ""
        def json(self): return {"candidates": [{"content": {"parts": [{"text": "ok "}, {"text": "done"}]}}],
                                "usageMetadata": {"totalTokenCount": 9}}
    seen = {}

    class Sess:
        def post(self, url, json=None, headers=None, timeout=None):
            seen.update(url=url, body=json, headers=headers)
            return Resp()
    class R:
        session, attempt_timeout = Sess(), 5
        now = staticmethod(lambda: 0.0)
    p = ProviderConfig(name="g", kind="openai", base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                       model="gemini-2.5-flash", api_key="K")
    ws = [WireMsg("system", "be brief"), WireMsg("user", "see", [NativeFile("image", "image/png", "c", b"I")]),
          WireMsg("assistant", "earlier")]
    text, tokens, hdr, err = call_gemini_chat(R(), p, ws, Request(json=True, max_tokens=50, temperature=0.2))
    assert (text, tokens, err) == ("ok done", 9, None)
    assert seen["url"] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    assert seen["headers"]["x-goog-api-key"] == "K"
    b = seen["body"]
    assert b["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert b["contents"][0]["parts"][1]["inlineData"] == {"mimeType": "image/png", "data": "SQ=="}
    assert b["contents"][1]["role"] == "model"
    assert b["generationConfig"] == {"temperature": 0.2, "maxOutputTokens": 50, "responseMimeType": "application/json"}


def test_history_stores_attachment_metadata_never_bytes(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock, caps=["vision"])
    resp = r.generate(Request(prompt="look", attachments=[Attachment("c.png", "image/png", PNG)]))
    e = r.get_history("default", resp.id)
    assert e.attachments[0].filename == "c.png" and e.attachments[0].handling == "native"
    assert e.messages[0].attachments[0].data == b"" and e.messages[0].attachments[0].filename == "c.png"


def test_caller_messages_are_not_mutated(make_router, mock):
    r = make_router()
    add_provider(r, mock, json_mode=False, system_role=False)
    mock.reply = '{"ok": true}'
    msgs = [Message("system", "SYS"), Message("user", "hello")]
    r.generate(Request(messages=msgs, json=True))
    assert [(m.role, m.content) for m in msgs] == [("system", "SYS"), ("user", "hello")]
    sent = mock.requests[0]["messages"]  # system folded into the user turn, JSON hint appended
    assert len(sent) == 1 and sent[0]["content"].startswith("SYS\n\nhello") and "valid JSON" in sent[0]["content"]


@pytest.mark.parametrize("tool", ["pdftotext", "pypdf"])
def test_pdf_attachment_as_text(tool, monkeypatch):
    if tool == "pypdf":
        monkeypatch.setattr(_attach.shutil, "which", lambda _name: None)
    elif not _attach.shutil.which("pdftotext"):
        pytest.skip("pdftotext is not installed")
    data = (Path(__file__).parent / "data" / "reportlab.pdf").read_bytes()
    assert "25 days" in _attach.pdf_to_text(data)
    with pytest.raises(ValueError):
        _attach.pdf_to_text(b"%PDF-1.4 broken")
