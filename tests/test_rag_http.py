"""The /v1/knowledge and /v1/rag routes."""
from __future__ import annotations

import base64
import json

import pytest
from starlette.testclient import TestClient

from airouter.server import new_handler
from airouter.types import Tenant
from conftest import add_provider
from test_rag import HR, Brain


@pytest.fixture
def api(make_router, mock, monkeypatch):
    for k in ("AIROUTER_RAG", "AIROUTER_RAG_URLS", "AIROUTER_QDRANT_URL"):
        monkeypatch.delenv(k, raising=False)
    r = make_router(history=True)
    add_provider(r, mock, "chat")
    add_provider(r, mock, "emb", model="e1", category="embed")
    _, key = r.create_tenant(Tenant(id="acme"))
    c = TestClient(new_handler(r, "adm"), headers={"Authorization": f"Bearer {key}"})
    c.brain, c.router_ = Brain(mock), r
    assert c.post("/v1/knowledge", json={"name": "Office docs"}).status_code == 201
    return c


def test_end_to_end(api):
    up = api.post("/v1/knowledge/office-docs/documents", files=[("files", ("hr.md", HR)), ("files", ("x.bin", b"\0\0"))],
                  data={"meta": '{"dep":"hr"}', "meta.year": "2026"}).json()
    assert (up["added"], up["failed"]) == (1, 1) and "unsupported file type" in up["results"][1]["error"]
    assert up["results"][0]["document"]["meta"] == {"dep": "hr", "year": "2026"}
    assert api.get("/v1/knowledge").json()["knowledge"][0]["chunks"] == 2
    assert api.get("/v1/knowledge/office-docs").json()["embed_model"] == "e1"
    hits = api.post("/v1/knowledge/office-docs/search", json={"query": "holiday", "filter": {"dep": "hr"}}).json()["hits"]
    assert hits[0]["section"] == "Policy > Annual leave"
    a = api.post("/v1/rag/query", json={"kb": "office-docs", "question": "How much holiday?", "verify": True}).json()
    assert a["grounded"] and a["citations"][0]["file"] == "hr.md" and a["verified"]["passed"] is True
    doc = api.get("/v1/knowledge/office-docs/documents").json()["documents"][0]["id"]
    assert api.post("/v1/knowledge/office-docs/reindex").json()["dimensions"] == 9
    gone = api.delete(f"/v1/knowledge/office-docs/documents/{doc}")
    assert gone.json() == {"deleted": True}
    gone = api.delete("/v1/knowledge/office-docs")
    assert gone.json() == {"deleted": True}
    assert api.get("/v1/knowledge").json() == {"knowledge": []}


def test_text_and_url_uploads(api):
    ok = api.post("/v1/knowledge/office-docs/documents", json={"name": "n.md", "text": "leave is 20 days", "meta": {"a": "b"}})
    assert ok.json()["added"] == 1
    r = api.post("/v1/knowledge/office-docs/documents", json={"url": "http://127.0.0.1/x"})
    assert r.status_code == 400 and "private network" in r.json()["error"]


def test_error_codes(api, monkeypatch):
    q = {"kb": "office-docs", "question": "x"}
    for call, code in ((lambda: api.post("/v1/knowledge", json={"name": "Office docs"}), 409),
                       (lambda: api.post("/v1/knowledge", json={}), 400),
                       (lambda: api.post("/v1/knowledge", content=b"[1]"), 400),
                       (lambda: api.get("/v1/knowledge/nope"), 404),
                       (lambda: api.post("/v1/rag/query", json={**q, "kb": "nope"}), 404),
                       (lambda: api.post("/v1/rag/query", json={**q, "k": "six"}), 400),
                       (lambda: api.post("/v1/rag/query", json={**q, "filter": {"a": 1}}), 400),
                       (lambda: api.post("/v1/knowledge/office-docs/documents", files={"files": ("a.bin", b"\0\0\0")}), 415),
                       (lambda: api.post("/v1/knowledge/office-docs/documents", files={"files": ("a.txt", b"x" * (20 << 20) + b"x")}), 413),
                       (lambda: api.post("/v1/knowledge/office-docs/documents", data={"meta": "[1]"}, files={"files": ("a", b"a")}), 400),
                       (lambda: api.get("/v1/knowledge", headers={"Authorization": "Bearer wrong"}), 401)):
        assert call().status_code == code


def events(resp):
    out = []
    for block in resp.text.strip().split("\n\n"):
        ev, data = block.split("\n", 1)
        out.append((ev.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return out


def test_streamed_answer(api):
    api.post("/v1/knowledge/office-docs/documents", files={"files": ("hr.md", HR)})
    api.brain.stream = ["Twenty ", "days [1]."]
    r = api.post("/v1/rag/query", json={"kb": "office-docs", "question": "leave", "stream": True})
    ev = events(r)
    assert r.headers["content-type"].startswith("text/event-stream")
    assert [e for e, _ in ev] == ["sources", "token", "token", "done"]
    assert ev[0][1]["citations"][0]["file"] == "hr.md" and ev[-1][1]["answer"] == "Twenty days [1]."
    assert api.post("/v1/rag/query", json={"kb": "nope", "question": "x", "stream": True}).status_code == 404
    api.brain.mock.handler = lambda p, b: api.brain.handle(p, b) if p.endswith("embeddings") else (500, None)
    ev = events(api.post("/v1/rag/query", json={"kb": "office-docs", "question": "leave", "stream": True}))
    assert [e for e, _ in ev] == ["sources", "error"] and "HTTP 500" in ev[1][1]["error"]


def test_spoken_question(api, mock2):
    api.post("/v1/knowledge/office-docs/documents", files={"files": ("hr.md", HR)})
    add_provider(api.router_, mock2, "stt", category="stt")
    add_provider(api.router_, mock2, "tts", category="tts")
    mock2.handler = lambda p, b: (200, {"text": "How much leave?"}) if "transcriptions" in p else (200, b"RIFFaudio")
    d = api.post("/v1/rag/voice", files={"audio": ("q.wav", b"abc")}, data={"kb": "office-docs"}).json()
    assert d["question"] == "How much leave?" and base64.b64decode(d["audio_base64"]) == b"RIFFaudio" and d["provider"] == "chat"
    assert api.post("/v1/rag/voice", data={"kb": "office-docs"}).status_code == 400


def test_works_without_an_embedding_provider(make_router, mock):
    r = make_router()
    add_provider(r, mock, "chat")
    _, key = r.create_tenant(Tenant(id="acme"))
    c = TestClient(new_handler(r), headers={"Authorization": f"Bearer {key}"})
    c.post("/v1/knowledge", json={"name": "d"})
    res = c.post("/v1/knowledge/d/documents", json={"name": "a.md", "text": "leave is 20 days"}).json()["results"][0]
    assert "no embedding provider" in res["note"]
    assert c.get("/v1/knowledge/d").json()["keyword_only"] is True
    assert c.post("/v1/rag/query", json={"kb": "d", "question": "leave days"}).json()["mode"] == "keyword"
    assert c.post("/v1/knowledge/d/reindex").status_code == 503


def test_can_be_turned_off(make_router, monkeypatch):
    monkeypatch.setenv("AIROUTER_RAG", "off")
    r = make_router()
    _, key = r.create_tenant(Tenant(id="acme"))
    c = TestClient(new_handler(r), headers={"Authorization": f"Bearer {key}"})
    x = c.get("/v1/knowledge")
    assert x.status_code == 503 and "AIROUTER_RAG=off" in x.json()["error"] and c.get("/v1/models").status_code == 200
