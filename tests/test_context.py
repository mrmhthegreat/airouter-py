"""Long conversations: context budgets, rolling summaries, summarize and fork."""
from __future__ import annotations

import pytest

from airouter.types import BadRequestError, ErrNoProviders, ErrNotFound, HistoryDelete, Request, Tenant
from conftest import add_provider

SUMMARY = "SUMMARY: the user is called Ali and likes tea."


@pytest.fixture
def chat(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock)
    state = {"fail_summary": False}

    def handler(path, body):
        if "running summary" in body["messages"][0]["content"]:
            if state["fail_summary"]:
                return 500, None
            return 200, {"choices": [{"message": {"content": SUMMARY}}]}
        return 200, {"choices": [{"message": {"content": "answer " + "x" * 1000}}]}
    mock.handler = handler

    def turns(n, conv="c1"):
        for i in range(n):
            r.generate(Request(prompt=f"question {i} " + "y" * 500, conversation_id=conv))
    return r, mock, state, turns


def ask(r, **kw):
    return r.generate(Request(prompt="now", conversation_id="c1", **kw))


def test_older_turns_are_folded_and_recent_ones_stay(chat):
    r, mock, _, turns = chat
    turns(8)
    resp = ask(r, context_mode="summary", history_turns=2)
    c = resp.context
    assert (c.mode, c.turns_sent, c.turns_summarized, c.new_summary) == ("summary", 2, 6, True)
    msgs = mock.requests[-1]["messages"]
    assert SUMMARY in msgs[0]["content"] and "6 earlier turns" in msgs[0]["content"]
    assert msgs[1]["content"].startswith("question 6") and len(msgs) == 6
    n = len(mock.requests)
    resp = ask(r, context_mode="summary", history_turns=2)  # the saved summary is reused
    assert len(mock.requests) == n + 1 and not resp.context.new_summary and resp.context.turns_summarized == 6


def test_short_chats_are_sent_word_for_word(chat):
    r, mock, _, turns = chat
    turns(2)
    resp = ask(r, context_mode="summary", history_turns=1)
    assert resp.context.turns_sent == 2 and resp.context.turns_summarized == 0


def test_a_failed_summary_does_not_fail_the_request(chat, mock2):
    r, mock, state, turns = chat
    turns(8)
    add_provider(r, mock2, "backup", priority=200)
    state["fail_summary"] = True
    mock2.handler = lambda p, b: ((500, None) if "running summary" in b["messages"][0]["content"] else
                                  (200, {"choices": [{"message": {"content": "ok"}}]}))
    r._states.clear(), r.refresh_providers()
    real, calls = r._generate, []

    def generate(req):  # only the summarizer fails
        calls.append(req)
        if "running summary" in req.system:
            raise ErrNoProviders("down")
        return real(req)
    r._generate = generate
    resp = ask(r, context_mode="summary", history_turns=2)
    assert resp.text and resp.context.trimmed and "could not write the summary" in resp.context.warning
    with pytest.raises(ErrNoProviders):
        r.summarize_conversation("", "c1", 0)


def test_context_chars_limits_recent_mode(chat):
    r, mock, _, turns = chat
    turns(5)
    resp = ask(r, history_turns=5, context_chars=3200)
    assert resp.context.turns_sent == 2 and resp.context.trimmed and resp.context.chars_used <= 3200


def test_summarize_and_fork(chat):
    r, mock, _, turns = chat
    turns(3)
    s = r.summarize_conversation("", "c1")
    assert s.turns == 3 and s.text == SUMMARY and s.covers_until
    r.fork_conversation("", "c1", "c2")
    mock.requests.clear()
    r.generate(Request(prompt="go on", conversation_id="c2", context_mode="summary"))
    assert SUMMARY in mock.requests[-1]["messages"][0]["content"]
    r.delete_history("", HistoryDelete(conversation_id="c1"))  # the summary goes with its conversation
    assert r.conversation_summary("", "c1") is None and r.conversation_summary("", "c2") is not None
    r.delete_history("", HistoryDelete(all=True))
    assert r.conversation_summary("", "c2") is None
    with pytest.raises(ErrNotFound):
        r.summarize_conversation("", "nothing-here")
    with pytest.raises(BadRequestError):
        r.fork_conversation("", "c2", "c2")


@pytest.mark.parametrize("kw", [
    {"context_mode": "magic"}, {"context_mode": "summary", "context_chars": -1},
    {"context_mode": "summary", "context_chars": 400_001}, {"history_turns": 51}])
def test_wrong_values_are_refused(chat, kw):
    with pytest.raises(BadRequestError):
        ask(chat[0], **kw)


def test_summary_needs_history(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock)
    r.create_tenant(Tenant(id="quiet", no_history=True))
    with pytest.raises(BadRequestError, match="turned off"):
        r.generate(Request(prompt="x", tenant_id="quiet", conversation_id="c", context_mode="summary"))
    with pytest.raises(BadRequestError, match="conversation_id"):
        r.generate(Request(prompt="x", context_mode="summary"))
