"""Smoke test of the real web UI: runs its JavaScript (jsdom) against a live server.

Skipped automatically when Node.js or jsdom is not installed. To run it:
    cd tests/ui && npm install --no-save jsdom
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from airouter import server as srv
from airouter.types import Attachment, Request, Tenant
from conftest import add_provider
from test_attachments import PNG

UI = Path(__file__).parent / "ui"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not (UI / "node_modules" / "jsdom").exists(),
    reason="needs node and jsdom (cd tests/ui && npm install --no-save jsdom)")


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


def drive(base: str, token: str) -> dict:
    p = subprocess.run(["node", "drive.js", base, token], cwd=UI, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def test_tenant_ui_renders_every_tab_and_chats(live):
    base, key = live
    d = drive(base, key)
    assert d["errors"] == []
    assert d["visibleTabs"] == ["chat", "history", "models", "usage", "connect"]
    assert "Write one sentence about rain" in d["tabs"]["history"] and "Describe this picture" in d["tabs"]["history"]
    assert "groq-mock" in d["tabs"]["usage"] and "50" in d["tabs"]["usage"]
    assert "speaks the OpenAI API" in d["tabs"]["connect"] and "Base URL" in d["tabs"]["connect"]
    assert "Rain is water falling from clouds." in d["chatLog"] and d["chatErr"] == ""
    assert "Hello from the UI test" in d["historyAfterChat"]   # the UI's own message was saved


def test_admin_ui_shows_tenants_and_models(live):
    base, _ = live
    d = drive(base, "adm")
    assert d["errors"] == [] and "admin" in d["visibleTabs"]
    assert "acme" in d["tabs"]["admin"] and "groq-mock" in d["tabs"]["admin"]
