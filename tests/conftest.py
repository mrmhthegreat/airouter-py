"""Shared pytest fixtures: a scriptable OpenAI-compatible mock provider and a router factory."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

import pytest

import airouter
from airouter import router as _router
from airouter.store import MemoryStore
from airouter.types import ProviderConfig


class MockProvider:
    """A tiny OpenAI-compatible server. Script it with ``status``, ``reply`` or ``handler``."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []   # parsed JSON bodies, in order
        self.paths: list[str] = []
        self.headers: list[dict[str, str]] = []
        self.status = 200
        self.reply = "hello from mock"
        self.handler: Optional[Callable[[str, dict[str, Any]], tuple[int, Any]]] = None
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any, **k: Any) -> None:  # silence
                pass

            def _serve(self) -> None:
                n = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw) if raw and raw[:1] in (b"{", b"[") else {"_raw": len(raw)}
                except ValueError:
                    body = {"_raw": len(raw)}
                outer.requests.append(body)
                outer.paths.append(self.path)
                outer.headers.append({k.lower(): v for k, v in self.headers.items()})
                if outer.handler:
                    status, payload = outer.handler(self.path, body)
                else:
                    status, payload = outer.status, None
                if payload is None:
                    if status == 200:
                        payload = {"choices": [{"message": {"role": "assistant", "content": outer.reply}}],
                                   "usage": {"total_tokens": 11}}
                    else:
                        payload = {"error": {"message": f"mock error {status}"}}
                data = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream" if isinstance(payload, (bytes, bytearray)) else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET = do_DELETE = _serve

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def mock():
    m = MockProvider()
    yield m
    m.close()


@pytest.fixture
def mock2():
    m = MockProvider()
    yield m
    m.close()


@pytest.fixture
def make_router():
    """Build a Router on a fresh MemoryStore. ``make_router(history=True)`` turns history on."""
    made = []

    def _make(history: bool = False, **opts: Any):
        hist = airouter.router.HistoryOptions(enabled=history)
        r = _router.new(_router.Options(store=MemoryStore(), history=hist, max_wait=2.0, **opts))
        made.append(r)
        return r

    yield _make


def add_provider(r, mock_or_url, name: str = "p1", *, model: str = "m1", category: str = "text",
                 tenant_id: str = "", priority: int = 100, caps: Optional[list[str]] = None, **kw: Any) -> ProviderConfig:
    url = mock_or_url.url if hasattr(mock_or_url, "url") else mock_or_url
    p = ProviderConfig(name=name, kind="openai", base_url=url, model=model, category=category,
                       api_key="test-key", tenant_id=tenant_id, priority=priority, caps=caps or [], **kw)
    p.validate()
    r.save_provider(p)
    r.refresh_providers()
    return p
