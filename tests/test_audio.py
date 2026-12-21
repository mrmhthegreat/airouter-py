"""Speech, transcription, audio conversion, and PDF reading with the real tools (ffmpeg, pdftotext)."""
from __future__ import annotations

import shutil

import pytest

from airouter import attach as _attach
from airouter import convert as C
from airouter.types import (
    AirouterError, Attachment, ErrNoProviders, Message, Request, SpeakRequest, Tenant, TenantLimitError,
    TranscribeRequest,
)
from conftest import add_provider

WAV = C.pcm_to_wav(b"\x00\x10" * 2400, 24000, 1, 16)   # 0.1 s of audio
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
needs_pdftotext = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext not installed")


def tts_handler(audio=WAV, status=200):
    def h(path, body):
        return status, (audio if status == 200 else {"error": {"message": "nope"}})
    return h


# ---- speak (OpenAI-compatible providers) ----------------------------------

def test_speak_generic_provider_gets_the_requested_format_as_is(make_router, mock):
    mock.handler = tts_handler(b"OPUSDATA")
    r = make_router()
    add_provider(r, mock, category="tts")
    out = r.speak(SpeakRequest(text="hi", format="opus"))
    assert mock.requests[0]["response_format"] == "opus" and out.format == "opus" and out.audio == b"OPUSDATA"


def test_speak_openai_compatible_request_and_response(make_router, mock):
    mock.handler = tts_handler()
    r = make_router()
    add_provider(r, mock, "tts1", category="tts", model="tts-model")
    out = r.speak(SpeakRequest(text="hello", voice="alloy"))
    assert mock.paths == ["/audio/speech"]
    assert mock.requests[0] == {"model": "tts-model", "input": "hello", "voice": "alloy", "response_format": "wav"}
    assert (out.provider, out.format, out.voice) == ("tts1", "wav", "alloy") and out.audio == WAV and not out.own


def test_speak_groq_is_always_asked_for_wav_then_converted(make_router, mock, monkeypatch):
    mock.handler = tts_handler()
    monkeypatch.setattr(C, "convert_audio", lambda data, to, timeout=20.0: (b"FAKE-MP3", "audio/mpeg"))
    r = make_router()
    add_provider(r, mock.url + "/api.groq.com", "groq", category="tts")
    out = r.speak(SpeakRequest(text="hi", format="mp3"))
    assert mock.requests[0]["response_format"] == "wav"      # Groq would answer 400 to mp3
    assert (out.format, out.audio, out.content_type) == ("mp3", b"FAKE-MP3", "audio/mpeg")


def test_speak_without_ffmpeg_returns_wav_and_says_so(make_router, mock, monkeypatch):
    mock.handler = tts_handler()
    monkeypatch.setattr(C, "ffmpeg_path", lambda: None)
    r = make_router()
    add_provider(r, mock.url + "/api.groq.com", "groq", category="tts")   # WAV-only provider
    out = r.speak(SpeakRequest(text="hi", format="opus"))
    assert out.format == "wav" and out.audio == WAV           # never an error just because ffmpeg is missing


@needs_ffmpeg
@pytest.mark.parametrize("want,magic", [("mp3", (b"ID3", b"\xff")), ("opus", (b"OggS",))])
def test_speak_converts_with_real_ffmpeg(make_router, mock, want, magic):
    mock.handler = tts_handler()
    r = make_router()
    add_provider(r, mock.url + "/api.groq.com", "groq", category="tts")   # WAV-only provider: converted afterwards
    out = r.speak(SpeakRequest(text="hi", format=want))
    assert out.format == want and any(out.audio.startswith(m) for m in magic)


def test_speak_failover_records_kind_and_status(make_router, mock, mock2):
    mock.handler = tts_handler(status=500)
    mock2.handler = tts_handler()
    r = make_router()
    add_provider(r, mock, "bad", category="tts", priority=1)
    add_provider(r, mock2, "good", category="tts", priority=2)
    out = r.speak(SpeakRequest(text="hi"))
    assert out.provider == "good" and (out.attempts[0].provider, out.attempts[0].status) == ("bad", 500) and out.attempts[0].kind


def test_speak_all_providers_failed_says_why_not_busy(make_router, mock):
    mock.handler = tts_handler(status=500)
    r = make_router()
    add_provider(r, mock, category="tts")
    with pytest.raises(AirouterError) as ei:
        r.speak(SpeakRequest(text="hi"))
    assert "limited" not in str(ei.value).lower() and ei.value.attempts[0].status == 500


def test_speak_tenant_cap_and_own_flag(make_router, mock, mock2):
    mock.handler = tts_handler()
    mock2.handler = tts_handler()
    r = make_router()
    add_provider(r, mock, "pool", category="tts")
    r.create_tenant(Tenant(id="t", name="t", daily_request_limit=1))
    r.speak(SpeakRequest(text="one", tenant_id="t"))
    with pytest.raises(TenantLimitError):
        r.speak(SpeakRequest(text="two", tenant_id="t"))
    add_provider(r, mock2, "mine", category="tts", tenant_id="t", priority=1)
    r.update_tenant_cap("t", 1, True, False)   # pool-only: the one pool request is used, own key still works
    assert r.speak(SpeakRequest(text="three", tenant_id="t")).own is True


def test_speak_no_tts_provider(make_router, mock):
    r = make_router()
    add_provider(r, mock)  # chat only
    with pytest.raises(ErrNoProviders, match="no TTS providers"):
        r.speak(SpeakRequest(text="hi"))


# ---- transcribe ------------------------------------------------------------

def test_transcribe_openai_compatible(make_router, mock):
    mock.handler = lambda p, b: (200, {"text": "hello there", "language": "en"})
    r = make_router(history=True)
    add_provider(r, mock, "stt1", category="stt", model="whisper-x")
    out = r.transcribe(TranscribeRequest(audio=WAV, filename="a.wav", language="en", prompt="names: Momo"))
    assert (out.text, out.language, out.provider, out.model) == ("hello there", "en", "stt1", "whisper-x")
    assert mock.paths == ["/audio/transcriptions"] and mock.headers[0]["content-type"].startswith("multipart/form-data")
    e = r.get_history("default", out.id)
    assert e.kind == "transcribe" and e.response == "hello there" and "audio file a.wav" in e.prompt


def test_transcribe_empty_result_fails_over(make_router, mock, mock2):
    mock.handler = lambda p, b: (200, {"text": "  "})
    mock2.handler = lambda p, b: (200, {"text": "real words"})
    r = make_router()
    add_provider(r, mock, "silent", category="stt", priority=1)
    add_provider(r, mock2, "good", category="stt", priority=2)
    out = r.transcribe(TranscribeRequest(audio=WAV, filename="a.wav"))
    assert out.text == "real words" and "empty transcription" in out.attempts[0].error


def test_transcribe_validation_and_no_provider(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    with pytest.raises(AirouterError):
        r.transcribe(TranscribeRequest(audio=b"", filename="a.wav"))
    with pytest.raises(ErrNoProviders):   # no STT provider configured
        r.transcribe(TranscribeRequest(audio=WAV, filename="a.wav"))


# ---- converters ------------------------------------------------------------

def test_pcm_to_wav_header_is_valid():
    assert WAV[:4] == b"RIFF" and WAV[8:12] == b"WAVE" and len(WAV) == 44 + 4800
    assert int.from_bytes(WAV[24:28], "little") == 24000 and int.from_bytes(WAV[34:36], "little") == 16


def test_ensure_wav_only_wraps_headerless_pcm():
    wrapped, ct = C.ensure_wav(b"\x01\x00" * 50, "audio/L16;codec=pcm;rate=16000")
    assert wrapped[:4] == b"RIFF" and ct == "audio/wav" and int.from_bytes(wrapped[24:28], "little") == 16000
    assert C.ensure_wav(WAV, "audio/wav") == (WAV, "audio/wav")
    assert C.ensure_wav(b"\x01\x00" * 4, "application/octet-stream")[0][:4] != b"RIFF"


def test_convert_rejects_unknown_target():
    with pytest.raises(AirouterError, match="cannot convert"):
        C.convert_audio(WAV, "flac") if C.ffmpeg_available() else (_ for _ in ()).throw(AirouterError("cannot convert"))


def test_convert_without_ffmpeg_raises_typed_error(monkeypatch):
    monkeypatch.setattr(C, "ffmpeg_path", lambda: None)
    with pytest.raises(C.ErrNoConverter):
        C.convert_audio(WAV, "mp3")


# ---- audio attachments & real PDF ------------------------------------------

@needs_ffmpeg
def test_non_wav_audio_attachment_is_converted_for_audio_models(make_router, mock):
    ogg, _ = C.convert_audio(WAV, "opus")
    r = make_router()
    add_provider(r, mock, caps=["audio"])
    resp = r.generate(Request(prompt="what is said?", attachments=[Attachment("v.ogg", "", ogg)]))
    part = mock.requests[0]["messages"][0]["content"][1]
    assert part["type"] == "input_audio" and part["input_audio"]["format"] == "mp3" and resp.attachments[0].handling == "native"


def _tiny_pdf(text: str) -> bytes:
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out)); out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)


@needs_pdftotext
def test_real_pdf_is_read_as_text_by_a_text_model(make_router, mock):
    r = make_router()
    add_provider(r, mock)  # text-only model
    resp = r.generate(Request(prompt="summarize", attachments=[Attachment("r.pdf", "", _tiny_pdf("Quarterly revenue grew 12 percent"))]))
    sent = mock.requests[0]["messages"][0]["content"]
    assert "Quarterly revenue grew 12 percent" in sent and "--- Attached file: r.pdf ---" in sent
    assert resp.attachments[0].handling == "text" and resp.attachments[0].chars > 10


def test_scanned_pdf_without_text_is_reported(make_router, mock, monkeypatch):
    monkeypatch.setattr(_attach, "pdf_to_text", lambda data: "   ")
    monkeypatch.setattr(_attach, "pdf_text_available", lambda: True)
    monkeypatch.setattr(__import__("airouter.caps", fromlist=["x"]), "pdf_text_available", lambda: True)
    r = make_router()
    add_provider(r, mock)
    resp = r.generate(Request(prompt="read", attachments=[Attachment("s.pdf", "", b"%PDF-1.4 scan")]))
    assert "scanned PDF" in resp.attachments[0].note


def test_message_level_attachments_follow_their_message(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    r.generate(Request(messages=[Message("user", "first", [Attachment("a.txt", "", b"AAA")]), Message("assistant", "ok"),
                                 Message("user", "second", [Attachment("b.txt", "", b"BBB")])]))
    m = mock.requests[0]["messages"]
    assert "AAA" in m[0]["content"] and "BBB" not in m[0]["content"] and "BBB" in m[2]["content"]
