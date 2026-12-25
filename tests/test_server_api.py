"""HTTP API: attachments, history, conversations, voices, embeddings, overview, tenant PATCH, errors."""
from __future__ import annotations

import base64
import threading
import time

import pytest
from starlette.testclient import TestClient

from airouter import server as srv
from airouter.types import Tenant
from conftest import add_provider
from test_attachments import PNG
from test_voices import CLONE, RACHEL, eleven, make_server

ADMIN = "admin-secret"


@pytest.fixture
def api(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock, "chat", caps=["vision"])
    _, key = r.create_tenant(Tenant(id="acme", name="Acme"))
    _, key2 = r.create_tenant(Tenant(id="other", name="Other"))
    c = TestClient(srv.new_handler(r, admin_token=ADMIN))
    c.router, c.mock, c.key, c.key2 = r, mock, key, key2
    c.h = {"Authorization": f"Bearer {key}"}
    c.h2 = {"Authorization": f"Bearer {key2}"}
    c.adm = {"Authorization": f"Bearer {ADMIN}"}
    return c


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def test_generate_json_with_attachment_and_history_headers(api):
    r = api.post("/v1/generate", headers={**api.h, "X-Conversation-ID": "c1"},
                 json={"prompt": "see", "attachments": [{"filename": "a.png", "data": b64(PNG)}]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["text"] == "hello from mock" and d["attachments"][0]["handling"] == "native" and d["id"].startswith("h_")
    assert r.headers["X-AIRouter-ID"] == d["id"] and r.headers["X-AIRouter-Provider"] == "chat"
    assert api.get("/v1/history", headers=api.h).json()["entries"][0]["conversation_id"] == "c1"


def test_generate_multipart_with_files(api):
    r = api.post("/v1/generate", headers=api.h, data={"prompt": "read it", "max_tokens": "50", "metadata": '{"u":"1"}'},
                 files=[("files", ("notes.txt", b"alpha beta", "text/plain")), ("files", ("p.png", PNG, "image/png"))])
    assert r.status_code == 200, r.text
    assert [a["kind"] for a in r.json()["attachments"]] == ["text", "image"]
    sent = api.mock.requests[-1]
    assert sent["max_tokens"] == 50
    assert api.router.list_history(__import__("airouter").types.HistoryQuery(tenant_id="acme"))[0][0].metadata == {"u": "1"}


@pytest.mark.parametrize("data,msg", [({"prompt": "x", "max_tokens": "abc"}, "max_tokens must be a number"),
                                      ({"prompt": "x", "metadata": "[1"}, "metadata must be a JSON object")])
def test_generate_multipart_validation(api, data, msg):
    r = api.post("/v1/generate", headers=api.h, data=data, files=[("files", ("a.txt", b"x", "text/plain"))])
    assert r.status_code == 400 and msg in r.json()["error"]


def test_no_capable_model_error_shape(make_router, mock):
    r = make_router()
    add_provider(r, mock)  # text only
    _, key = r.create_tenant(Tenant(id="t", name="t"))
    c = TestClient(srv.new_handler(r, ADMIN))
    out = c.post("/v1/generate", headers={"Authorization": f"Bearer {key}"},
                 json={"prompt": "x", "attachments": [{"filename": "a.png", "data": b64(PNG)}]})
    assert out.status_code == 400
    assert out.json()["needs"] == ["vision"] and "p1" in out.json()["reasons"]


def test_history_list_get_delete_and_tenant_isolation(api):
    ids = [api.post("/v1/generate", headers=api.h, json={"prompt": f"q{i}", "conversation_id": "c"}).json()["id"] for i in range(3)]
    api.post("/v1/generate", headers=api.h2, json={"prompt": "other tenant"})
    lst = api.get("/v1/history?limit=2", headers=api.h).json()
    assert len(lst["entries"]) == 2 and lst["next_cursor"] and lst["saving"] is True and lst["preview"] is True
    assert "messages" not in lst["entries"][0]
    page2 = api.get("/v1/history", headers=api.h, params={"limit": 2, "cursor": lst["next_cursor"]}).json()
    assert len(page2["entries"]) == 1
    assert api.get(f"/v1/history/{ids[0]}", headers=api.h).json()["prompt"] == "q0"
    assert api.get(f"/v1/history/{ids[0]}", headers=api.h2).status_code == 404            # never across tenants
    gone = api.delete(f"/v1/history/{ids[0]}", headers=api.h2)
    assert gone.status_code == 404
    gone = api.delete(f"/v1/history/{ids[0]}", headers=api.h)
    assert gone.json() == {"deleted": 1}
    assert api.get("/v1/history?q=q1", headers=api.h).json()["entries"][0]["prompt"] == "q1"
    assert api.get("/v1/history?limit=0", headers=api.h).status_code == 400
    assert api.get("/v1/history?since=nonsense", headers=api.h).status_code == 400
    gone = api.delete("/v1/history", headers=api.h)
    assert gone.status_code == 400                    # refuses an empty filter
    gone = api.delete("/v1/history?all=1", headers=api.h)
    assert gone.json() == {"deleted": 2}
    assert len(api.get("/v1/history", headers=api.h2).json()["entries"]) == 1


def test_conversations_endpoints(api):
    for i in range(2):
        api.post("/v1/generate", headers=api.h, json={"prompt": f"hello {i}", "conversation_id": "talk"})
    cs = api.get("/v1/conversations", headers=api.h).json()["conversations"]
    assert cs[0]["conversation_id"] == "talk" and cs[0]["entries"] == 2
    d = api.get("/v1/conversations/talk", headers=api.h).json()
    assert d["title"] == "hello 0" and [e["prompt"] for e in d["entries"]] == ["hello 0", "hello 1"]
    assert api.get("/v1/conversations/nope", headers=api.h).status_code == 404
    gone = api.delete("/v1/conversations/talk", headers=api.h)
    assert gone.json() == {"deleted": 2}
    gone = api.delete("/v1/conversations/talk", headers=api.h)
    assert gone.status_code == 404


def test_history_turns_via_http(api):
    api.mock.reply = "A1"
    api.post("/v1/generate", headers=api.h, json={"prompt": "Q1", "conversation_id": "c"})
    api.post("/v1/generate", headers=api.h, json={"prompt": "Q2", "conversation_id": "c", "history_turns": 5})
    assert [(m["role"], m["content"]) for m in api.mock.requests[-1]["messages"]] == [("user", "Q1"), ("assistant", "A1"), ("user", "Q2")]
    bad = api.post("/v1/generate", headers=api.h, json={"prompt": "x", "history_turns": 2})
    assert bad.status_code == 400 and "conversation_id" in bad.json()["error"]


def test_purge_is_admin_only(api):
    api.post("/v1/generate", headers=api.h, json={"prompt": "x"})
    assert api.post("/v1/history/purge", headers=api.h, json={"older_than_days": 1}).status_code == 401
    assert api.post("/v1/history/purge", headers=api.adm, json={"older_than": "bogus"}).status_code == 400
    assert api.post("/v1/history/purge", headers=api.adm, json={"older_than_days": 1}).json() == {"deleted": 0}


def test_chat_completions_content_parts_and_headers(api):
    msg = {"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64(PNG)}"}}]}
    r = api.post("/v1/chat/completions", headers={**api.h, "X-Conversation-ID": "oa"},
                 json={"model": "auto", "messages": [msg], "metadata": {"k": 1}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["choices"][0]["message"]["content"] == "hello from mock"
    assert d["airouter"]["attachments"][0]["kind"] == "image" and d["airouter"]["id"].startswith("h_")
    assert r.headers["X-AIRouter-ID"] == d["airouter"]["id"]
    assert api.get("/v1/history", headers=api.h).json()["entries"][0]["metadata"] == {"k": "1"}


@pytest.mark.parametrize("part,msg", [
    ({"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}, "does not download"),
    ({"type": "file", "file": {"file_id": "f1"}}, "file_id is not supported"),
    ({"type": "video", "video": {}}, "not supported"),
    ({"type": "input_audio", "input_audio": {"data": "!!!"}}, "not valid base64"),
])
def test_chat_completions_rejects_bad_parts(api, part, msg):
    r = api.post("/v1/chat/completions", headers=api.h, json={"messages": [{"role": "user", "content": [part]}]})
    assert r.status_code == 400 and msg in r.json()["error"]["message"]


def test_embeddings_endpoint(make_router, mock):
    mock.handler = lambda p, b: (200, {"data": [{"index": i, "embedding": [0.1, 0.2]} for i in range(len(b["input"]))]})
    r = make_router(history=True)
    add_provider(r, mock, "emb", category="embed", model="emb-model")
    _, key = r.create_tenant(Tenant(id="t", name="t"))
    c = TestClient(srv.new_handler(r, ADMIN))
    h = {"Authorization": f"Bearer {key}"}
    out = c.post("/v1/embeddings", headers=h, json={"model": "emb-model", "input": ["a", "b"]})
    assert out.status_code == 200, out.text
    d = out.json()
    assert d["object"] == "list" and [x["index"] for x in d["data"]] == [0, 1] and d["data"][0]["embedding"] == [0.1, 0.2]
    assert d["airouter"]["dimensions"] == 2 and out.headers["X-AIRouter-Model"] == "emb-model"
    assert c.post("/v1/embeddings", headers=h, json={"input": "one"}).status_code == 200
    assert c.post("/v1/embeddings", headers=h, json={"input": [1, 2]}).status_code == 400
    assert c.post("/v1/embeddings", headers=h, json={"input": "x", "model": "nope"}).status_code == 404
    assert c.post("/v1/embeddings", headers=h, json={"input": "x", "encoding_format": "base64"}).status_code == 400


def test_voices_endpoints_clone_list_delete_share(make_router, mock):
    make_server(mock, clone_name="Voice1")
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    _, key = r.create_tenant(Tenant(id="t", name="t"))
    c = TestClient(srv.new_handler(r, ADMIN))
    adm, h = {"Authorization": f"Bearer {ADMIN}"}, {"Authorization": f"Bearer {key}"}
    assert RACHEL in {v["id"] for v in c.get("/v1/voices", headers=adm).json()["voices"]}
    no_consent = c.post("/v1/voices/clone", headers=adm, data={"name": "Voice1"}, files=[("files", ("a.mp3", b"X", "audio/mpeg"))])
    assert no_consent.status_code == 400 and "permission" in no_consent.json()["error"]
    ok = c.post("/v1/voices/clone", headers=adm, data={"name": "Voice1", "consent": "true"}, files=[("files", ("a.mp3", b"X", "audio/mpeg"))])
    assert ok.status_code == 201 and ok.json()["id"] == CLONE and ok.json()["cloned"] is True
    assert CLONE not in {v["id"] for v in c.get("/v1/voices", headers=h).json()["voices"]}   # private until shared
    assert c.post(f"/v1/voices/{CLONE}/share", headers=h, json={"shared": True}).status_code == 401
    assert c.post(f"/v1/voices/{CLONE}/share", headers=adm, json={}).status_code == 400
    assert c.post(f"/v1/voices/{CLONE}/share", headers=adm, json={"shared": True}).json() == {"id": CLONE, "shared": True}
    assert CLONE in {v["id"] for v in c.get("/v1/voices", headers=h).json()["voices"]}
    sp = c.post("/v1/speak", headers=h, json={"text": "hi", "voice": CLONE, "format": "mp3", "voice_settings": {"stability": 0.4}})
    assert sp.status_code == 200 and sp.headers["X-AIRouter-Voice"] == CLONE
    gone = c.delete(f"/v1/voices/{CLONE}", headers=h)
    assert gone.status_code == 404                     # not the owner
    gone = c.delete(f"/v1/voices/{CLONE}", headers=adm)
    assert gone.json() == {"deleted": True}


def test_unknown_voice_is_404_voice_not_found(make_router, mock):
    make_server(mock)
    r = make_router()
    add_provider(r, eleven(mock), "el", category="tts")
    _, key = r.create_tenant(Tenant(id="t", name="t"))
    c = TestClient(srv.new_handler(r, ADMIN))
    out = c.post("/v1/speak", headers={"Authorization": f"Bearer {key}"}, json={"text": "x", "voice": "Nobody"})
    assert out.status_code == 404


def test_overview_and_tenant_patch(api):
    api.post("/v1/generate", headers=api.h, json={"prompt": "x"})
    r = api.patch("/v1/tenants/acme", headers=api.adm, json={"daily_request_limit": 5, "pool_only_cap": True, "history": False})
    assert r.status_code == 200 and r.json()["pool_only_cap"] is True and r.json()["daily_request_limit"] == 5
    ov = api.get("/v1/overview", headers=api.h).json()
    assert ov["cap"] == {"limit": 5, "used": 1, "remaining": 4, "pool_only": True, "reached": False,
                         "resets_in_seconds": ov["cap"]["resets_in_seconds"], "own_requests_today": 0, "pool_requests_today": 1}
    assert ov["tenant"]["no_history"] is True and ov["shared"][0]["name"] == "chat" and ov["usage"]["requests_today"] == 1
    assert "id" not in api.post("/v1/generate", headers=api.h, json={"prompt": "y"}).json()   # history off for this tenant
    assert api.get("/v1/history", headers=api.h).json()["saving"] is False
    assert api.patch("/v1/tenants/acme", headers=api.h, json={"disabled": True}).status_code == 401
    assert api.patch("/v1/tenants/ghost", headers=api.adm, json={}).status_code == 404
    assert api.patch("/v1/tenants/acme", headers=api.adm, json={"daily_request_limit": -1}).status_code == 400


def test_provider_caps_and_discover_actions(api):
    pid = next(p.id for p in api.router.store.list_providers() if p.name == "chat")
    assert api.post(f"/v1/providers/{pid}/caps", headers=api.adm, json={"caps": ["pdf"]}).status_code == 200
    st = next(p for p in api.get("/v1/usage", headers=api.h).json()["providers"] if p["name"] == "chat")
    assert st["caps"] == ["pdf"] and st["caps_source"] == "manual"
    assert api.post(f"/v1/providers/{pid}/caps", headers=api.adm, json={"caps": ["telepathy"]}).status_code == 400
    assert api.post(f"/v1/providers/{pid}/caps", headers=api.adm, json={"auto": True}).status_code == 200
    assert api.post(f"/v1/providers/{pid}/discover", headers=api.adm).status_code == 400    # plain OpenAI-style: cannot report


def test_slow_provider_does_not_block_the_server(make_router, mock):
    """A slow LLM call must not freeze other requests (router calls run in worker threads)."""
    def slow(path, body):
        time.sleep(1.0)
        return 200, None
    mock.handler = slow
    r = make_router()
    add_provider(r, mock)
    _, key = r.create_tenant(Tenant(id="t", name="t"))
    c = TestClient(srv.new_handler(r, ADMIN))
    t0 = time.time()
    done = []
    th = threading.Thread(target=lambda: done.append(c.post("/v1/generate", headers={"Authorization": f"Bearer {key}"}, json={"prompt": "x"})))
    th.start()
    time.sleep(0.2)
    fast = time.time()
    assert c.get("/healthz").status_code == 200
    assert time.time() - fast < 0.5, "healthz was blocked by a slow generate call"
    th.join()
    assert done[0].status_code == 200 and time.time() - t0 >= 1.0


def test_me_history_toggle_and_cannot_lift_own_quota(api):
    r = api.patch("/v1/me", headers=api.h, json={"history": False, "daily_request_limit": 99999})
    assert r.status_code == 200 and r.json()["tenant"]["no_history"] is True
    assert r.json()["tenant"]["daily_request_limit"] == 0           # a tenant must not lift its own quota
    assert "id" not in api.post("/v1/generate", headers=api.h, json={"prompt": "x"}).json()
    assert api.patch("/v1/me", headers=api.h, json={"history": True}).json()["tenant"].get("no_history") is None


def test_me_provider_caps_actions(api):
    r = api.router
    from airouter.types import ProviderConfig
    own = ProviderConfig(name="mine", tenant_id="acme", kind="openai", base_url=api.mock.url, model="m", api_key="k")
    own.validate(); r.save_provider(own); r.refresh_providers()
    assert api.post(f"/v1/me/providers/{own.id}/caps", headers=api.h, json={"caps": ["vision"]}).status_code == 200
    mine = next(p for p in api.get("/v1/me/providers", headers=api.h).json()["own"] if p["name"] == "mine")
    assert mine["caps"] == ["vision"] and mine["caps_source"] == "manual"
    assert api.post(f"/v1/me/providers/{own.id}/caps", headers=api.h, json={"auto": True}).status_code == 200
    other = next(p.id for p in r.store.list_providers() if p.name == "chat")
    assert api.post(f"/v1/me/providers/{other}/caps", headers=api.h, json={"caps": []}).status_code == 404  # not yours


def test_presets_shape_matches_go_server(api):
    d = api.get("/v1/presets").json()
    assert set(d["groq"]) == {"Kind", "BaseURL", "APIKeyEnv", "ResetTZ", "JSONMode", "SystemRole", "Category"}
    assert d["groq"]["BaseURL"] == "https://api.groq.com/openai/v1"
    fp = api.get("/v1/presets/free-pool?category=text").json()
    assert isinstance(fp, (dict, list)) and fp


def test_every_openapi_operation_is_served():
    """The shared OpenAPI spec (docs/openapi.yaml) and the server must not drift apart."""
    import re
    from pathlib import Path
    import yaml
    from airouter.router import Options, new
    from airouter.store import MemoryStore
    spec = yaml.safe_load((Path(__file__).parent.parent / "docs" / "openapi.yaml").read_text(encoding="utf-8"))
    app = srv.new_handler(new(Options(store=MemoryStore())), "adm")
    norm = lambda p: re.sub(r"\{[^}]+\}", "{}", p)  # noqa: E731
    have = {(m, norm(rt.path)) for rt in app.routes for m in (getattr(rt, "methods", None) or [])}
    missing = [(m.upper(), p) for p, ops in spec["paths"].items() for m in ops
               if m.upper() in ("GET", "POST", "PATCH", "DELETE", "PUT") and (m.upper(), norm(p)) not in have]
    assert missing == []
