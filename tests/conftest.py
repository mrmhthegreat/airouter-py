"""Shared pytest fixtures: a scriptable OpenAI-compatible mock provider and a router factory."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

import pytest

import airouter
import airouter.router as _router
from airouter.store import MemoryStore
from airouter.types import ProviderConfig


class Stream:
    """A streamed answer for ``MockProvider.handler``."""

    def __init__(self, pieces: list[str], pause: float = 0.0, cut: bool = False) -> None:
        self.pieces, self.pause, self.cut = pieces, pause, cut


def sse(*words: str, tokens: int = 0) -> list[str]:
    out = [f"data: {json.dumps({'choices': [{'delta': {'content': w}}]})}\n\n" for w in words]
    if tokens:
        out.append(f"data: {json.dumps({'choices': [], 'usage': {'total_tokens': tokens}})}\n\n")
    return out + ["data: [DONE]\n\n"]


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
                if isinstance(payload, Stream):
                    self._stream(payload)
                    return
                data = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream" if isinstance(payload, (bytes, bytearray)) else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, s: "Stream") -> None:
                """Send pieces one by one with chunked encoding; a cut-off stream ends without its last chunk."""
                self.protocol_version = "HTTP/1.1"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                for piece in s.pieces:
                    raw = piece.encode()
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(raw), raw))
                    self.wfile.flush()
                    if s.pause:
                        time.sleep(s.pause)
                if not s.cut:
                    self.wfile.write(b"0\r\n\r\n")
                self.close_connection = True

            do_POST = do_GET = do_DELETE = do_PUT = _serve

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
