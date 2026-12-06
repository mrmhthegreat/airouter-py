"""A provider that is DOWN (connection refused, slow, hangs up) must fail over, for every request type."""
from __future__ import annotations

import socket
import threading

import pytest
import requests

from airouter import limiter
from airouter.types import EmbedRequest, Request, SpeakRequest, TranscribeRequest
from conftest import add_provider


@pytest.fixture
def dead_url():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()  # nobody listens here
    return f"http://127.0.0.1:{port}"


def test_chat_fails_over_when_provider_refuses_connections(make_router, mock, dead_url):
    r = make_router()
    add_provider(r, dead_url, "down", priority=1)
    add_provider(r, mock, "up", priority=2)
    resp = r.generate(Request(prompt="hi"))
    assert resp.provider == "up" and resp.attempts[0].provider == "down" and resp.attempts[0].kind == "transient"


def test_speak_transcribe_and_embed_fail_over_too(make_router, mock, mock2, dead_url):
    mock.handler = lambda p, b: (200, b"WAVDATA")
    r = make_router()
    add_provider(r, dead_url, "tts-down", category="tts", priority=1)
    add_provider(r, mock, "tts-up", category="tts", priority=2)
    assert r.speak(SpeakRequest(text="hi")).provider == "tts-up"

    mock2.handler = lambda p, b: (200, {"text": "heard you"})
    add_provider(r, dead_url, "stt-down", category="stt", priority=1)
    add_provider(r, mock2, "stt-up", category="stt", priority=2)
    assert r.transcribe(TranscribeRequest(audio=b"RIFFxxxxWAVE", filename="a.wav")).provider == "stt-up"

    mock.handler = lambda p, b: (200, {"data": [{"index": 0, "embedding": [1.0]}]})
    add_provider(r, dead_url, "emb-down", category="embed", priority=1)
    add_provider(r, mock, "emb-up", category="embed", priority=2)
    assert r.embed(EmbedRequest(texts=["x"])).provider == "emb-up"


def test_provider_that_hangs_up_mid_response_fails_over(make_router, mock):
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(5)
    port = srv.getsockname()[1]

    def accept_and_drop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(1024); c.close()          # read the request, then hang up without answering
    threading.Thread(target=accept_and_drop, daemon=True).start()
    try:
        r = make_router()
        add_provider(r, f"http://127.0.0.1:{port}", "flaky", priority=1)
        add_provider(r, mock, "steady", priority=2)
        assert r.generate(Request(prompt="hi")).provider == "steady"
    finally:
        srv.close()


@pytest.mark.parametrize("err,expect", [
    (requests.ConnectionError("Connection refused"), True),
    (requests.exceptions.ChunkedEncodingError("broken"), True),
    (ValueError("name or service not known"), True),
    (ValueError("something else"), False),
])
def test_network_error_classification(err, expect):
    assert limiter._is_network_err(err) is expect


def test_all_providers_down_raises_a_clear_error_not_a_crash(make_router, dead_url):
    r = make_router()
    add_provider(r, dead_url, "only")
    with pytest.raises(Exception) as ei:
        r.generate(Request(prompt="hi"))
    assert not isinstance(ei.value, AttributeError)
