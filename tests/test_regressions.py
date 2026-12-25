"""Bugs that were fixed once and must stay fixed."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from email.utils import formatdate

import pytest

from airouter import limiter as L
from airouter import store as ST
from airouter.types import (
    AllFailedError, EmbedRequest, ErrNoProviders, ProviderConfig, Request, SpeakRequest, Tenant, TenantLimitError,
    TranscribeRequest, parse_iso,
)
from conftest import add_provider


def test_gemini_transcription_uses_paths_that_exist(make_router, mock):
    """The preset's base URL ends in /v1beta, but uploads live at /upload/v1beta."""
    r = make_router()
    p = add_provider(r, mock.url + "/v1beta", "gem", model="gemini-3.5-transcribe", category="stt")
    from airouter import transcribe as T

    def handler(path, body):
        if path.startswith("/upload/v1beta/files"):
            return 200, {"file": {"name": "files/abc", "uri": "https://x/files/abc"}}
        if path == "/v1beta/files/abc":
            return 200, {"state": "ACTIVE"}
        if path == "/v1beta/interactions":
            return 200, {"output_text": "hello there"}
        return 404, None
    mock.handler = handler
    text, _, err = T._call_transcribe_gemini(r, p, TranscribeRequest(audio=b"123", filename="a.wav"))
    assert (text, err) == ("hello there", None)
    assert mock.paths[0].startswith("/upload/v1beta/files?")


def test_tenant_cap_follows_the_tenants_own_day(make_router, mock):
    """At 03:00 UTC it is still yesterday in California, where the provider's day starts later."""
    now = [1_800_068_400.0]  # 2027-01-16 03:00 UTC
    r = make_router(now=lambda: now[0])
    add_provider(r, mock, reset_tz="America/Los_Angeles")
    r.create_tenant(Tenant(id="acme", tz="UTC", daily_request_limit=2))
    for _ in range(2):
        r.generate(Request(prompt="x", tenant_id="acme"))
    with pytest.raises(TenantLimitError):
        r.generate(Request(prompt="x", tenant_id="acme"))
    cap = r.tenant_overview("acme").cap
    assert (cap.used, cap.remaining, cap.reached) == (2, 0, True)
    now[0] += 86400
    r.generate(Request(prompt="x", tenant_id="acme"))


def test_tokens_are_booked_on_the_right_request():
    st = L.ProviderState()
    st.hits = [L.RequestHit(1.0, 1500), L.RequestHit(2.0, 1500)]
    st.inflight = 2
    st.release(1.0, 10)  # the first one finishes first
    st.release(2.0, 9000)
    assert [h.tokens for h in st.hits] == [10, 9000]


def test_short_speech_is_not_held_to_one_request_a_minute(make_router, mock):
    r = make_router()
    add_provider(r, mock, category="tts", tpm=1200)
    mock.handler = lambda p, b: (200, b"RIFF....")
    for _ in range(4):
        r.speak(SpeakRequest(text="Hello there"))


def test_replacing_a_key_wins_over_the_environment(make_router, mock, monkeypatch):
    monkeypatch.setenv("OLD_KEY", "old")
    r = make_router()
    p = ProviderConfig(name="p", kind="openai", base_url=mock.url, model="m", api_key_env="OLD_KEY")
    r.save_provider(p)
    r.set_provider_key(p.id, "new")
    r.generate(Request(prompt="x"))
    assert mock.headers[-1]["authorization"] == "Bearer new"


def test_retry_after_as_a_date_is_followed_for_speech(make_router, mock):
    r = make_router()
    p = add_provider(r, mock, category="tts")
    mock.status = 429
    from airouter import speak as SP
    real = r.session.post

    def post(*a, **kw):
        resp = real(*a, **kw)
        resp.headers["Retry-After"] = formatdate(r.now() + 90, usegmt=True)
        return resp
    r.session.post = post
    err = SP._call_speak(r, p, SpeakRequest(text="hi"))[-1]
    assert 80 < err.retry_after <= 90


def test_nothing_set_up_is_reported_as_such(make_router):
    r = make_router()
    for call in (lambda: r.speak(SpeakRequest(text="x")), lambda: r.transcribe(TranscribeRequest(audio=b"x")),
                 lambda: r.embed(EmbedRequest(texts=["x"])), r.list_voices):
        with pytest.raises(ErrNoProviders):
            call()


def test_failed_transcription_says_why(make_router, mock):
    r = make_router()
    add_provider(r, mock, category="stt")
    mock.status = 400
    mock.handler = lambda p, b: (500, None)
    with pytest.raises(AllFailedError, match="HTTP 500"):
        r.transcribe(TranscribeRequest(audio=b"abc"))


def test_a_cut_off_answer_is_an_outage(make_router, mock, mock2):
    from conftest import Stream
    r = make_router()
    add_provider(r, mock, "a", priority=1)
    add_provider(r, mock2, "b", priority=2)
    mock.handler = lambda p, b: (200, Stream(['{"choices":[{"mess'], cut=True))
    resp = r.generate(Request(prompt="x"))
    assert resp.provider == "b" and resp.attempts[0].kind == "transient"


def test_saved_times_do_not_depend_on_the_time_zone():
    """A pause read back was off by the machine's UTC offset."""
    code = ("from airouter.types import parse_iso; "
            "print(parse_iso('2026-12-22T01:02:03Z'), parse_iso('2026-12-22T06:02:03.123456789+05:00'))")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "TZ": "Asia/Karachi"}, capture_output=True, text=True)
    assert out.stdout.split() == ["1797901323.0", "1797901323.123456"], out.stderr
    assert parse_iso("") == 0.0 and parse_iso("garbage") == 0.0


def test_stored_keys_can_be_read_with_and_without_padding():
    st = ST.EncryptedStore(ST.MemoryStore(), b"s")
    for key in ("k", "ke", "key", "keys"):
        sealed = st._seal(key)
        assert not sealed.endswith("=") and st._open(sealed) == key
        body = sealed[len(ST.ENC_PREFIX):]
        assert st._open(ST.ENC_PREFIX + body + "=" * (-len(body) % 4)) == key


def test_log_messages_are_formatted(tmp_path, capsys):
    from airouter import cli
    r = cli._open_router(str(tmp_path / "a.db"))
    r.logf("provider %s paused for %d s", "groq", 5)
    assert "[airouter] provider groq paused for 5 s" in capsys.readouterr().err


def test_parallel_requests_count_exactly(make_router, mock):
    r = make_router()
    add_provider(r, mock, workers=8)
    r.create_tenant(Tenant(id="t", daily_request_limit=100))
    ts = [threading.Thread(target=lambda: r.generate(Request(prompt="x", tenant_id="t"))) for _ in range(8)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert r.tenant_overview("t").cap.used == 8


@pytest.mark.parametrize("model,sent", [("gpt-4.1", True), ("gpt-5-mini", False), ("gpt-6-luna", False), ("o3", False)])
def test_openai_reasoning_models_get_no_temperature(model, sent):
    from airouter.router_client import openai_fixed_temperature
    from airouter.types import ProviderConfig

    p = ProviderConfig(name="o", kind="openai", base_url="https://api.openai.com/v1", model=model)
    assert openai_fixed_temperature(p) is not sent


def test_a_service_is_recognised_by_its_host_not_by_any_mention_of_it():
    from airouter.types import served_by
    for url in ("https://api.openai.com/v1", "https://API.OpenAI.com:443/v1", "https://eu.api.openai.com/v1",
                "https://proxy.example.net/api.openai.com/v1"):  # the last one goes through a proxy
        assert served_by(url, "api.openai.com"), url
    for url in ("https://api.openai.com.example.net/v1", "https://notapi.openai.com/v1", "https://example.net/?u=api.openai.com",
                "https://example.net/v1", "http://[bad", ""):
        assert not served_by(url, "api.openai.com"), url
