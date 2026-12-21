"""Smoke test of the real web UI: runs its JavaScript (jsdom) against a live server.

Skipped automatically when Node.js or jsdom is not installed. To run it:
    npm install --prefix tests/ui
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn

from airouter import server as srv
from airouter.types import Attachment, Request, Tenant
from conftest import Stream, add_provider, sse
from test_attachments import PNG

UI = Path(__file__).parent / "ui"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not (UI / "node_modules" / "jsdom").exists(),
    reason="needs node and jsdom (npm install --prefix tests/ui)")


@pytest.fixture
def live(make_router, mock):
    r = make_router(history=True)
    add_provider(r, mock, "groq-mock", model="llama-4-scout", caps=["vision"])
    _, key = r.create_tenant(Tenant(id="acme", name="Acme", daily_request_limit=50, pool_only_cap=True))
    mock.reply = "Rain is water falling from clouds."
    r.generate(Request(prompt="Write one sentence about rain", tenant_id="acme", conversation_id="rain"))
    r.generate(Request(prompt="Describe this picture", tenant_id="acme", attachments=[Attachment("cat.png", "", PNG)]))
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(srv.new_handler(r, "adm"), host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True); t.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}/", key
    server.should_exit = True
    t.join(5)


def drive(base: str, token: str, *more: str) -> dict:
    p = subprocess.run(["node", "drive.js", base, token, *more], cwd=UI, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def test_tenant_ui_renders_every_tab_and_chats(live):
    base, key = live
    d = drive(base, key)
    assert d["errors"] == []
    assert d["visibleTabs"] == ["chat", "history", "knowledge", "models", "usage", "connect"]
    assert "Write one sentence about rain" in d["tabs"]["history"] and "Describe this picture" in d["tabs"]["history"]
    assert "groq-mock" in d["tabs"]["usage"] and "50" in d["tabs"]["usage"]
    assert "speaks the OpenAI API" in d["tabs"]["connect"] and "Base URL" in d["tabs"]["connect"]
    assert "Rain is water falling from clouds." in d["chatLog"] and d["chatErr"] == ""
    assert "Hello from the UI test" in d["historyAfterChat"]   # the UI's own message was saved


def test_answers_are_formatted_and_cannot_inject_anything(live, mock):
    mock.reply = ("**bold** <img src=x onerror=alert(1)> [x](javascript:alert(1))\n\n- one\n- two\n\n```html\n<script>alert(1)</script>\n```\n\n"
                  "| a | b |\n|---|---|\n| 1 | <iframe> |")
    d = drive(*live)
    assert d["errors"] == [] and d["injected"] == 0
    assert d["formatted"] == ["strong", "li", ".codebox pre", "table td"]
    assert "<img src=x onerror=alert(1)>" in d["chatLog"]  # shown as text


def test_knowledge_without_an_embedding_provider(live, mock):
    base, key = live
    req = urllib.request.Request(base + "v1/knowledge", b'{"name":"Docs"}', {"Authorization": "Bearer " + key})
    urllib.request.urlopen(req).read()
    req = urllib.request.Request(base + "v1/knowledge/docs/documents", b'{"name":"a.md","text":"Leave is 20 days."}',
                                 {"Authorization": "Bearer " + key})
    urllib.request.urlopen(req).read()
    mock.handler = lambda p, b: (200, Stream(sse("20 days ", "[1]."))) if b.get("stream") else (200, None)
    d = drive(base, key, "how many days leave")
    assert d["errors"] == [] and d["cites"] == 1
    assert "exact words only" in d["knowledge"] and "Turn on search by meaning" in d["knowledge"]
    assert "20 days" in d["knowledge"] and "used" in d["knowledge"]


def test_admin_ui_shows_tenants_and_models(live):
    base, _ = live
    d = drive(base, "adm")
    assert d["errors"] == [] and "admin" in d["visibleTabs"]
    assert "acme" in d["tabs"]["admin"] and "groq-mock" in d["tabs"]["admin"]
