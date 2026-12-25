"""Embeddings: batching, ordering, dimension checks, failover, history, tenant rules."""
from __future__ import annotations

import pytest

from airouter.types import AirouterError, BadRequestError, EmbedRequest, ErrNoProviders, Tenant, TenantLimitError
from conftest import add_provider


def _vec_handler(dim=3, log=None):
    def h(path, body):
        if log is not None:
            log.append(body)
        data = [{"index": i, "embedding": [float(i)] * dim} for i in range(len(body["input"]))]
        return 200, {"data": data}
    return h


def test_embed_basic(make_router, mock):
    mock.handler = _vec_handler()
    r = make_router()
    add_provider(r, mock, category="embed", model="emb-1")
    resp = r.embed(EmbedRequest(texts=["a", "b"]))
    assert resp.vectors == [[0.0] * 3, [1.0] * 3] and resp.dimensions == 3 and resp.model == "emb-1"
    assert resp.tokens == 2 // 4 + 2 and mock.paths == ["/embeddings"]
    assert mock.requests[0] == {"model": "emb-1", "input": ["a", "b"]}
    assert mock.headers[0]["authorization"] == "Bearer test-key"


def test_embed_batches_to_one_provider_and_keeps_order(make_router, mock):
    log: list = []
    mock.handler = _vec_handler(log=log)
    r = make_router()
    add_provider(r, mock, category="embed")
    resp = r.embed(EmbedRequest(texts=[f"t{i}" for i in range(250)]))
    assert [len(b["input"]) for b in log] == [100, 100, 50] and len(resp.vectors) == 250


def test_response_index_reorders(make_router, mock):
    mock.handler = lambda p, b: (200, {"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]})
    r = make_router()
    add_provider(r, mock, category="embed")
    assert r.embed(EmbedRequest(texts=["x", "y"])).vectors == [[1.0], [2.0]]


@pytest.mark.parametrize("req,msg", [
    (EmbedRequest(texts=[]), "required"),
    (EmbedRequest(texts=["ok", "  "]), "text 1 is empty"),
    (EmbedRequest(texts=["a"] * 2001), "at most 2000"),
    (EmbedRequest(texts=["a"], dimensions=-1), "0 or more"),
])
def test_validation(make_router, mock, req, msg):
    r = make_router()
    add_provider(r, mock, category="embed")
    with pytest.raises(BadRequestError, match=msg):
        r.embed(req)


def test_no_embed_provider_configured(make_router, mock):
    r = make_router()
    add_provider(r, mock)  # a text provider is not an embedding provider
    with pytest.raises(ErrNoProviders, match="no embedding providers"):
        r.embed(EmbedRequest(texts=["x"]))


def test_dimensions_mismatch_skips_provider_without_punishing(make_router, mock, mock2):
    mock.handler = _vec_handler(dim=4)
    mock2.handler = _vec_handler(dim=8)
    r = make_router()
    add_provider(r, mock, "small", category="embed", priority=1)
    add_provider(r, mock2, "big", category="embed", priority=2)
    resp = r.embed(EmbedRequest(texts=["x"], dimensions=8))
    assert resp.provider == "big" and resp.dimensions == 8
    assert mock.requests[0]["dimensions"] == 8
    assert resp.attempts[0].provider == "small" and "4 dimensions, 8 requested" in resp.attempts[0].error


def test_failover_and_attempt_kind(make_router, mock, mock2):
    mock.status = 500
    mock2.handler = _vec_handler()
    r = make_router()
    add_provider(r, mock, "bad", category="embed", priority=1)
    add_provider(r, mock2, "good", category="embed", priority=2)
    resp = r.embed(EmbedRequest(texts=["x"]))
    assert resp.provider == "good" and resp.attempts[0].status == 500 and resp.attempts[0].kind


def test_all_fail(make_router, mock):
    mock.status = 500
    r = make_router()
    add_provider(r, mock, category="embed")
    with pytest.raises(AirouterError):
        r.embed(EmbedRequest(texts=["x"]))


def test_history_saves_counts_not_texts(make_router, mock):
    mock.handler = _vec_handler(dim=5)
    r = make_router(history=True)
    add_provider(r, mock, category="embed")
    resp = r.embed(EmbedRequest(texts=["secret text", "more"]))
    e = r.get_history("default", resp.id)
    assert e.kind == "embed" and e.metadata == {"dimensions": "5"} and "secret" not in e.prompt
    assert e.prompt == "(2 texts, 15 characters)"


def test_tenant_cap_applies(make_router, mock):
    mock.handler = _vec_handler()
    r = make_router()
    add_provider(r, mock, category="embed")
    r.create_tenant(Tenant(id="t", name="T", daily_request_limit=1))
    r.embed(EmbedRequest(texts=["x"], tenant_id="t"))
    with pytest.raises(TenantLimitError):
        r.embed(EmbedRequest(texts=["x"], tenant_id="t"))
