"""Admin routes, tenant privacy, long conversations over HTTP, upload limits, CORS."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from airouter import server
from airouter.server import new_handler
from airouter.types import ProviderConfig, Tenant
from conftest import add_provider

ADM = {"Authorization": "Bearer adm"}


@pytest.fixture
def r(make_router):
    return make_router(history=True)


@pytest.fixture
def c(r):
    return TestClient(new_handler(r, "adm"), headers=ADM)


@pytest.fixture
def tenant(r):
    _, key = r.create_tenant(Tenant(id="acme"))
    return {"Authorization": f"Bearer {key}"}


@pytest.mark.parametrize("body,code", [
    ({"id": "ok.id-1", "daily_request_limit": "5"}, 201), ({"id": "a b"}, 400), ({"id": ""}, 400), ({"id": "_cap:x"}, 400),
    ({"id": "x", "daily_request_limit": "many"}, 400), ({"id": "x", "daily_request_limit": -1}, 400),
    ({"id": "x", "tz": "Mars/Base"}, 400), ({"id": "default"}, 409)])
def test_create_tenant(c, body, code):
    resp = c.post("/v1/tenants", json=body)
    assert resp.status_code == code, resp.text
    if code == 201:
        assert resp.json()["tenant"]["daily_request_limit"] == 5


def test_import_accepts_a_list_one_object_and_the_export_format(c, tenant):
    one = {"preset": "groq", "model": "m1", "api_key": "k"}
    for body, name in ((one, "groq-m1"), ([{**one, "model": "m2"}], "groq-m2"), ({"providers": [{**one, "model": "m3"}]}, "groq-m3")):
        assert c.post("/v1/me/import", json=body, headers=tenant).json()["added"] == [name]
    for bad in ({}, [], [1], [{"model": 5}], "x"):
        assert c.post("/v1/me/import", json=bad, headers=tenant).status_code == 400


def test_admin_adds_shared_models_with_a_pasted_key(c, r):
    d = c.post("/v1/providers/catalog", json={"preset": "groq", "api_key": "gsk", "models": ["openai/gpt-oss-20b", "nope"]}).json()
    assert d["added"] == ["groq-openai/gpt-oss-20b"] and "not in the catalog" in d["skipped"][0]
    again = c.post("/v1/providers/catalog", json={"preset": "groq", "api_key": "gsk", "models": ["openai/gpt-oss-20b"]}).json()
    assert again["added"] == [] and "already in the shared pool" in again["skipped"][0]
    assert c.post("/v1/providers/catalog", json={"preset": "groq"}).status_code == 400
    assert c.post("/v1/providers/catalog", json={"preset": "zzz", "api_key": "x"}).status_code == 400
    p = r.store.list_providers()[0]
    assert (p.api_key, p.api_key_env, p.tenant_id) == ("gsk", "", "")
    assert c.post(f"/v1/providers/{p.id}/limits", json={"rpm": 7, "priority": 0}).json() == {"id": p.id, "ok": True}
    p = r.store.list_providers()[0]
    assert p.rpm == 7 and p.priority == 100
    assert c.post(f"/v1/providers/{p.id}/limits", json={"rpm": -1}).status_code == 400
    assert c.post(f"/v1/providers/{p.id}/limits", json={"rpm": "x"}).status_code == 400
    assert c.post("/v1/providers/999/limits", json={"rpm": 1}).status_code == 404


def test_saving_a_provider_keeps_its_key_and_names_itself(c, r):
    d = c.post("/v1/providers", json={"preset": "groq", "model": "m", "api_key": "secret", "caps": ["vision"]}).json()
    assert d["name"] == "groq-m" and "secret" not in str(d) and d["caps"] == ["vision"]
    assert c.post("/v1/providers", json={"id": d["id"], "preset": "groq", "name": "groq-m", "model": "m2"}).status_code == 201
    p = r.store.list_providers()[0]
    assert (p.api_key, p.model) == ("secret", "m2")
    assert c.post("/v1/providers", json={"preset": "groq", "name": "groq-m", "model": "m", "api_key": "x"}).status_code == 409
    assert c.post("/v1/providers", json={"preset": "groq", "model": "m", "rpm": "x"}).status_code == 400


def test_usage_hides_the_operators_keys(c, r, mock, tenant):
    add_provider(r, mock, "shared")
    r.save_provider(ProviderConfig(name="mine", kind="openai", base_url=mock.url, model="m", api_key="my-own-key", tenant_id="acme"))
    ps = {p["name"]: p for p in c.get("/v1/usage", headers=tenant).json()["providers"]}
    assert "key_hint" not in ps["shared"] and "base_url" not in ps["shared"] and ps["mine"]["key_hint"]
    assert {p["name"]: p for p in c.get("/v1/usage").json()["providers"]}["shared"]["key_hint"]


def test_conversation_summary_routes(c, r, mock, tenant):
    add_provider(r, mock)
    mock.reply = "They talked about rain."
    url = "/v1/conversations/c1"
    assert c.post(url + "/summarize", headers=tenant).status_code == 404
    assert c.get(url + "/summary", headers=tenant).json() == {"conversation_id": "c1", "summary": None}
    c.post("/v1/generate", json={"prompt": "rain?", "conversation_id": "c1"}, headers=tenant)
    assert c.post(url + "/summarize", json={"keep": 0}, headers=tenant).json()["summary"] == mock.reply
    assert c.post(url + "/summarize", json={"keep": "x"}, headers=tenant).status_code == 400
    f = c.post(url + "/fork", headers=tenant).json()
    assert f["conversation_id"].startswith("c-") and f["summary"]["turns"] == 1
    assert c.get(url, headers=tenant).json()["summary"]["turns"] == 1
    d = c.post("/v1/chat/completions", headers=tenant, json={
        "model": "auto", "messages": [{"role": "user", "content": "go on"}], "conversation_id": f["conversation_id"],
        "context_mode": "summary"}).json()
    assert d["airouter"]["context"]["turns_summarized"] == 1
    assert c.post("/v1/generate", json={"prompt": "x", "context_mode": "odd"}, headers=tenant).status_code == 400


def test_recordings_over_the_limit_are_refused(c, r, mock, monkeypatch):
    add_provider(r, mock, category="stt")
    mock.handler = lambda p, b: (200, {"text": "ok"})
    monkeypatch.setattr(server, "MAX_AUDIO_BYTES", 1000)
    assert c.post("/v1/transcribe", files={"file": ("a.wav", b"x" * 1001)}).status_code == 413
    assert c.post("/v1/transcribe", files={"file": ("a.wav", b"x" * (3 << 20))}).status_code == 413
    assert c.post("/v1/transcribe", files={"file": ("a.wav", b"x" * 1000)}).json()["text"] == "ok"


def test_nothing_set_up_answers_503(c):
    assert c.post("/v1/speak", json={"text": "hi"}).status_code == 503
    assert c.post("/v1/transcribe", files={"file": ("a.wav", b"x")}).status_code == 503
    assert c.post("/v1/embeddings", json={"input": "x", "model": "auto"}).status_code == 503


def test_catalog_filter(c, tenant):
    d = c.get("/v1/me/catalog?preset=groq", headers=tenant).json()
    assert {m["preset"] for m in d["models"]} == {"groq"} == {p["preset"] for p in d["providers"]} and d["custom_urls"] is False


def test_invalid_json_is_the_callers_mistake(c):
    for path in ("/v1/chat/completions", "/v1/generate", "/v1/audio/speech", "/v1/providers", "/v1/embeddings"):
        assert c.post(path, content=b"{oops").status_code == 400, path


def test_browser_apps_may_use_every_method_and_header(r):
    c = TestClient(new_handler(r, "adm", cors="https://app.example"))
    resp = c.options("/v1/me", headers={
        "Origin": "https://app.example", "Access-Control-Request-Method": "PATCH",
        "Access-Control-Request-Headers": "authorization,x-conversation-id,x-airouter-no-history"})
    assert resp.status_code == 200 and "PATCH" in resp.headers["access-control-allow-methods"]
