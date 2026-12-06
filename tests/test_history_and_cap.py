"""History recording, conversation context, retention, and the tenant cap gate (incl. pool-only)."""
from __future__ import annotations

import pytest

from airouter.types import (
    BadRequestError, ErrNotFound, HistoryDelete, HistoryQuery, Request, Tenant, TenantLimitError,
)
from conftest import add_provider


def test_generate_saves_history_and_returns_id(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock)
    resp = r.generate(Request(prompt="hi there", system="be nice", conversation_id="c1", metadata={"k": "v"}))
    assert resp.text == "hello from mock" and resp.id.startswith("h_") and resp.own is False
    e = r.get_history("default", resp.id)
    assert (e.prompt, e.system, e.response, e.status, e.provider, e.tokens) == ("hi there", "be nice", "hello from mock", "ok", "p1", 11)
    assert e.metadata == {"k": "v"} and e.conversation_id == "c1" and e.kind == "chat"


def test_history_off_by_default_and_per_request_and_per_tenant(make_router, mock):
    r = make_router(history=False)
    add_provider(r, mock)
    assert r.generate(Request(prompt="x")).id == ""
    assert r.list_history(HistoryQuery())[0] == []

    r2 = make_router(history=True)
    add_provider(r2, mock)
    assert r2.generate(Request(prompt="x", no_history=True)).id == ""
    r2.create_tenant(Tenant(id="t2", name="T2"))
    r2.set_tenant_history("t2", False)
    assert r2.generate(Request(prompt="x", tenant_id="t2")).id == ""
    r2.set_tenant_history("t2", True)
    assert r2.generate(Request(prompt="x", tenant_id="t2")).id != ""


def test_failed_request_is_saved_with_error_and_attempts(make_router, mock):
    mock.status = 500
    r = make_router(history=True)
    add_provider(r, mock)
    with pytest.raises(Exception):
        r.generate(Request(prompt="boom"))
    es, _ = r.list_history(HistoryQuery(status="error"))
    assert len(es) == 1 and es[0].prompt == "boom" and es[0].error and es[0].attempts[0].status == 500


def test_history_turns_replays_conversation_oldest_first(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock)
    for i in range(3):
        mock.reply = f"answer {i}"
        r.generate(Request(prompt=f"q{i}", conversation_id="chat"))
    mock.requests.clear()
    r.generate(Request(prompt="q3", conversation_id="chat", history_turns=2))
    sent = [(m["role"], m["content"]) for m in mock.requests[0]["messages"]]
    assert sent == [("user", "q1"), ("assistant", "answer 1"), ("user", "q2"), ("assistant", "answer 2"), ("user", "q3")]
    # the saved entry keeps only what the caller sent
    es, _ = r.list_history(HistoryQuery(conversation_id="chat", limit=1))
    assert es[0].prompt == "q3" and len(es[0].messages) == 1


@pytest.mark.parametrize("kw,msg", [
    (dict(history_turns=2), "conversation_id"),
    (dict(history_turns=99, conversation_id="c"), "between 1 and 50"),
])
def test_history_turns_validation(make_router, mock, kw, msg):
    r = make_router(history=True)
    add_provider(r, mock)
    with pytest.raises(BadRequestError, match=msg):
        r.generate(Request(prompt="x", **kw))


def test_history_turns_needs_history_on(make_router, mock):
    r = make_router(history=False)
    add_provider(r, mock)
    with pytest.raises(BadRequestError, match="turned on"):
        r.generate(Request(prompt="x", conversation_id="c", history_turns=1))


def test_delete_requires_a_filter_and_isolates_tenants(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock)
    r.create_tenant(Tenant(id="other", name="O"))
    a = r.generate(Request(prompt="a", conversation_id="c"))
    r.generate(Request(prompt="b", tenant_id="other", conversation_id="c"))
    with pytest.raises(BadRequestError):
        r.delete_history("default", HistoryDelete())
    assert r.delete_history("default", HistoryDelete(ids=[a.id])) == 1
    assert len(r.list_history(HistoryQuery(tenant_id="other"))[0]) == 1
    with pytest.raises(ErrNotFound):
        r.get_history("other", a.id)


def test_conversations_list_and_detail_order(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock)
    for i in range(3):
        r.generate(Request(prompt=f"turn {i}", conversation_id="conv"))
    cs = r.conversations("default")
    assert cs[0].conversation_id == "conv" and cs[0].entries == 3 and cs[0].title == "turn 0"
    assert [e.prompt for e in r.conversation("default", "conv")] == ["turn 0", "turn 1", "turn 2"]
    with pytest.raises(ErrNotFound):
        r.conversation("default", "nope")


def test_long_text_is_truncated_on_utf8_boundary(make_router, mock):
    r = make_router(history=True)
    r._hist.opts.max_body_bytes = 10
    add_provider(r, mock)
    mock.reply = "é" * 20
    resp = r.generate(Request(prompt="x"))
    e = r.get_history("default", resp.id)
    assert e.truncated and e.response == "é" * 5


def test_ids_strictly_increase_within_one_clock_tick(make_router, mock):
    r = make_router(history=True)
    r.now = lambda: 1_700_000_000.0  # frozen clock
    add_provider(r, mock)
    ids = [r.generate(Request(prompt=str(i))).id for i in range(5)]
    assert ids == sorted(ids) and len(set(ids)) == 5


def test_retention_purges_old_entries(make_router, mock):
    r = make_router(history=True)
    r._hist.opts.retention = 3600
    add_provider(r, mock)
    r.store.add_history(__import__("airouter").types.HistoryEntry(id="old", tenant_id="default", created_ns=1, kind="chat"))
    r.generate(Request(prompt="new"))
    assert r.get_history("default", "new") if False else r.store.get_history("default", "old") is None


# ---- tenant cap gate -------------------------------------------------------

def test_normal_cap_blocks_when_used_up(make_router, mock):
    r = make_router()
    add_provider(r, mock)
    r.create_tenant(Tenant(id="t", name="T", daily_request_limit=2))
    r.generate(Request(prompt="1", tenant_id="t"))
    r.generate(Request(prompt="2", tenant_id="t"))
    with pytest.raises(TenantLimitError) as ei:
        r.generate(Request(prompt="3", tenant_id="t"))
    assert 0 < ei.value.retry_after <= 86400


def test_pool_only_cap_counts_pool_not_own_and_falls_back_to_own(make_router, mock, mock2):
    r = make_router()
    add_provider(r, mock, "pool")
    r.create_tenant(Tenant(id="t", name="T", daily_request_limit=1, pool_only_cap=True))
    add_provider(r, mock2, "mine", tenant_id="t", priority=1)  # own providers always go first
    mock2.reply = "from own"
    for _ in range(3):  # own answers do not count toward a pool-only cap
        assert r.generate(Request(prompt="x", tenant_id="t")).own is True
    r.set_disabled(next(p.id for p in r.store.list_providers() if p.name == "mine"), True)
    r.refresh_providers()
    r.generate(Request(prompt="x", tenant_id="t"))  # one pool request is allowed
    with pytest.raises(TenantLimitError):  # pool cap used and own provider disabled -> stop
        r.generate(Request(prompt="x", tenant_id="t"))
    r.set_disabled(next(p.id for p in r.store.list_providers() if p.name == "mine"), False)
    r.refresh_providers()
    resp = r.generate(Request(prompt="x", tenant_id="t"))  # own key keeps working past the cap
    assert resp.own and resp.text == "from own"
