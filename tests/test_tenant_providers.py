"""Tenant self-service (/v1/me/*): own models and keys, limits, isolation, import/export, error codes."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from airouter import server as srv
from airouter.router import Options, TenantPolicy, new
from airouter.store import MemoryStore
from airouter.types import Tenant


@pytest.fixture
def api():
    r = new(Options(store=MemoryStore(), tenant_policy=TenantPolicy(max_providers=2)))
    _, ka = r.create_tenant(Tenant(id="a", name="A"))
    _, kb = r.create_tenant(Tenant(id="b", name="B"))
    c = TestClient(srv.new_handler(r, "adm"))
    c.r, c.ha, c.hb = r, {"Authorization": f"Bearer {ka}"}, {"Authorization": f"Bearer {kb}"}
    return c


def add_groq(c, h=None, model="llama-3.3-70b-versatile", key="gsk_secret"):
    return c.post("/v1/me/providers", headers=h or c.ha, json={"preset": "groq", "model": model, "api_key": key})


def test_add_list_never_returns_the_key(api):
    r = add_groq(api)
    assert r.status_code == 201 and "gsk_secret" not in r.text
    d = r.json()
    assert d["base_url"] == "https://api.groq.com/openai/v1" and d["tenant_id"] == "a"
    lst = api.get("/v1/me/providers", headers=api.ha).json()
    assert [p["model"] for p in lst["own"]] == ["llama-3.3-70b-versatile"] and "gsk_secret" not in str(lst)
    assert api.get("/v1/me/providers", headers=api.hb).json()["own"] == []        # B sees nothing of A's


def test_stored_key_is_not_plaintext_in_the_database_and_not_readable_by_others(tmp_path):
    from airouter.store import EncryptedStore, SQLStore
    path = str(tmp_path / "enc.db")
    r = new(Options(store=EncryptedStore(SQLStore(path), b"k" * 32)))
    _, key = r.create_tenant(Tenant(id="a", name="A"))
    c = TestClient(srv.new_handler(r, "adm"))
    assert add_groq(c, {"Authorization": f"Bearer {key}"}, key="gsk_TOPSECRET").status_code == 201
    import sqlite3
    raw = sqlite3.connect(path).execute("SELECT api_key FROM providers").fetchone()[0]
    assert "gsk_TOPSECRET" not in raw and raw                                       # encrypted at rest


@pytest.mark.parametrize("body,msg", [
    ({"kind": "openai", "base_url": "http://x.test/v1", "model": "m", "api_key": "k", "name": "c"}, "custom URLs are disabled"),
    ({"preset": "groq", "model": "m", "api_key": "k", "api_key_env": "X"}, None),
    ({"preset": "groq", "model": "", "api_key": "k"}, None),
])
def test_bad_input_is_a_400_never_a_500(api, body, msg):
    r = api.post("/v1/me/providers", headers=api.ha, json=body)
    assert r.status_code == 400, r.text
    if msg:
        assert msg in r.json()["error"]


def test_duplicate_and_max_models_per_tenant(api):
    assert add_groq(api).status_code == 201
    dup = add_groq(api)
    assert dup.status_code == 400 and "already have" in dup.json()["error"]
    assert add_groq(api, model="llama-3.1-8b-instant").status_code == 201
    over = add_groq(api, model="gemma2-9b-it")
    assert over.status_code == 400 and "limit reached" in over.json()["error"]


def test_actions_limits_key_enable_disable_reset(api):
    pid = add_groq(api).json()["id"]
    base = f"/v1/me/providers/{pid}"
    assert api.post(base + "/limits", headers=api.ha, json={"rpm": 7, "rpd": 70, "tpm": 700, "workers": 2}).status_code == 200
    p = api.r.store.list_providers()[0]
    assert (p.rpm, p.rpd, p.tpm, p.workers) == (7, 70, 700, 2)
    assert api.post(base + "/limits", headers=api.ha, json={"rpm": -1}).status_code == 400
    assert api.post(base + "/key", headers=api.ha, json={"api_key": "gsk_new"}).status_code == 200
    assert api.r.store.list_providers()[0].api_key == "gsk_new"
    assert api.post(base + "/disable", headers=api.ha).status_code == 200 and api.r.store.list_providers()[0].disabled
    assert api.post(base + "/enable", headers=api.ha).status_code == 200 and not api.r.store.list_providers()[0].disabled
    assert api.post(base + "/reset", headers=api.ha).status_code == 200
    assert api.post(base + "/explode", headers=api.ha).status_code == 404


def test_tenants_cannot_touch_each_others_models(api):
    pid = add_groq(api).json()["id"]
    for method, path, body in (("post", f"/v1/me/providers/{pid}/disable", None), ("post", f"/v1/me/providers/{pid}/key", {"api_key": "x"}),
                               ("post", f"/v1/me/providers/{pid}/limits", {"rpm": 1}), ("post", f"/v1/me/providers/{pid}/caps", {"caps": []}),
                               ("delete", f"/v1/me/providers/{pid}", None)):
        r = getattr(api, method)(path, headers=api.hb, **({"json": body} if body is not None else {}))
        assert r.status_code == 404, (path, r.status_code)       # "not found", never "forbidden": no existence leak
    assert not api.r.store.list_providers()[0].disabled


def test_delete_removes_model_and_second_delete_is_404(api):
    pid = add_groq(api).json()["id"]
    gone = api.delete(f"/v1/me/providers/{pid}", headers=api.ha)
    assert gone.json() == {"deleted": True}
    gone = api.delete(f"/v1/me/providers/{pid}", headers=api.ha)
    assert gone.status_code == 404


def test_export_import_roundtrip_without_keys_leaking_to_other_tenants(api):
    add_groq(api)
    exp = api.get("/v1/me/export", headers=api.ha).json()
    assert exp["providers"][0]["model"] == "llama-3.3-70b-versatile"
    assert api.get("/v1/me/export", headers=api.hb).json()["providers"] == []
    imp = api.post("/v1/me/import", headers=api.hb, json={"providers": [{**exp["providers"][0], "api_key": "gsk_b_key"}]})
    assert imp.status_code in (200, 201), imp.text
    assert [p.tenant_id for p in api.r.store.list_providers()] == ["a", "b"]


def test_catalog_and_ollama_unreachable_is_reported_not_an_error(api):
    cat = api.get("/v1/me/catalog", headers=api.ha).json()
    assert {"preset", "kind", "key_env", "needs_key"} <= set(cat["providers"][0])
    ol = api.get("/v1/me/ollama", headers=api.ha)
    assert ol.status_code == 200 and ol.json()["available"] is False and ol.json()["models"] == []


def test_unauthenticated_and_bad_keys(api):
    assert api.get("/v1/me/providers").status_code == 401
    assert api.get("/v1/me/providers", headers={"Authorization": "Bearer air_nope"}).status_code == 401


def test_tenant_can_declare_capabilities_when_adding_a_model(api):
    r = api.post("/v1/me/providers", headers=api.ha,
                 json={"preset": "groq", "model": "llama-4-scout-17b", "api_key": "k", "caps": ["vision"]})
    assert r.status_code == 201, r.text
    assert api.r.store.list_providers()[0].caps == ["vision"]
    bad = api.post("/v1/me/providers", headers=api.ha, json={"preset": "groq", "model": "other", "api_key": "k", "caps": ["telepathy"]})
    assert bad.status_code == 400
