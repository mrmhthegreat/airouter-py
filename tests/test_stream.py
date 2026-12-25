"""Real streaming: Request.on_token receives the answer as the provider writes it."""
from __future__ import annotations

import time

import pytest

from airouter.types import AllFailedError, ProviderConfig, Request
from conftest import Stream, add_provider, sse


def ask(r, **kw):
    got: list[str] = []
    return r.generate(Request(prompt="hi", on_token=got.append, **kw)), got


def test_pieces_arrive_while_the_answer_is_written(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    mock.handler = lambda p, b: (200, Stream(sse("Hel", "lo ", "wörld", tokens=42), pause=0.15))
    times: list[float] = []
    got: list[str] = []
    resp = r.generate(Request(prompt="hi", on_token=lambda t: (got.append(t), times.append(time.monotonic()))))
    assert got == ["Hel", "lo ", "wörld"] and resp.text == "Hello wörld" and resp.tokens == 42
    assert times[-1] - times[0] > 0.2, "the words must not be held back until the end"
    assert mock.requests[0]["stream"] is True


def test_no_streaming_unless_asked(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    r.generate(Request(prompt="hi"))
    assert "stream" not in mock.requests[0]


def test_fails_over_before_the_first_piece_but_not_after(make_router, mock, mock2):
    r = make_router()
    add_provider(r, mock, "a", priority=1)
    add_provider(r, mock2, "b", priority=2)
    mock.status = 500
    mock2.handler = lambda p, b: (200, Stream(sse("ok")))
    resp, got = ask(r)
    assert resp.provider == "b" and got == ["ok"] and resp.attempts[0].provider == "a"

    r = make_router()
    add_provider(r, mock, "a", priority=1)
    add_provider(r, mock2, "b", priority=2)
    mock.handler = lambda p, b: (200, Stream(sse("half an ")[:1], cut=True))
    before = len(mock2.requests)
    got = []
    with pytest.raises(AllFailedError, match="stopped in the middle"):
        r.generate(Request(prompt="hi", on_token=got.append))
    assert got == ["half an "] and len(mock2.requests) == before


def test_error_inside_the_stream(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    mock.handler = lambda p, b: (200, Stream(['data: {"error":{"message":"overloaded"}}\n\n']))
    with pytest.raises(AllFailedError, match="overloaded"):
        ask(r)


def test_ollama_lines(make_router, mock):
    r = make_router()
    r.save_provider(ProviderConfig(name="o", kind="ollama", base_url=mock.url, model="m"))
    mock.handler = lambda p, b: (200, Stream([
        '{"message":{"content":"a"}}\n{"message":{"con', 'tent":"b"}}\n',
        '{"message":{"content":""},"done":true,"prompt_eval_count":3,"eval_count":4}\n']))
    resp, got = ask(r)
    assert resp.text == "ab" and got == ["a", "b"] and resp.tokens == 7


def test_a_plain_json_answer_is_accepted(make_router, mock):
    r = make_router()
    add_provider(r, mock)  # the mock ignores "stream": true
    resp, got = ask(r)
    assert resp.text == mock.reply and got == [mock.reply] and resp.tokens == 11
