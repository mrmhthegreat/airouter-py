"""The SQLite schema is a file format that other programs open: change it only by adding to it."""
from __future__ import annotations

import sqlite3

import pytest

from airouter.store import SQLStore

GOLDEN = {
    "context_summaries": ["tenant_id", "conversation_id", "summary", "covers_until", "turns", "updated_ns"],
    "history": ["id", "tenant_id", "created_ns", "kind", "conversation_id", "provider", "model", "own", "status",
                "error", "system", "prompt", "response", "tokens", "latency_ms", "truncated", "data"],
    "provider_pause": ["provider_id", "until", "reason"],
    "providers": ["id", "name", "tenant_id", "kind", "base_url", "api_key_env", "api_key", "model", "priority", "rpm",
                  "rpd", "tpm", "ash", "asd", "workers", "reset_tz", "json_mode", "system_role", "disabled",
                  "category", "caps", "caps_source"],
    "tenants": ["id", "name", "api_key_hash", "tz", "daily_request_limit", "disabled", "created_at", "pool_only_cap",
                "no_history"],
    "usage": ["tenant_id", "provider_id", "day", "requests", "tokens", "errors"],
    "voices": ["voice_id", "tenant_id", "provider_id", "name", "description", "created_at", "shared"],
}
INDEXES = {"history_conv", "history_tenant_time", "usage_provider_day", "voices_tenant"}


def _cols(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def test_fresh_database_matches_golden_schema():
    db = SQLStore(":memory:")._db
    assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")} == set(GOLDEN)
    for t, cols in GOLDEN.items():
        assert _cols(db, t) == cols, t
    assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")} == INDEXES


def test_old_database_is_upgraded_in_place(tmp_path):
    """A database made by an older release (no caps, history, voices, pool-only) opens and is migrated."""
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE tenants(id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', api_key_hash TEXT NOT NULL DEFAULT '',
      tz TEXT NOT NULL DEFAULT 'UTC', daily_request_limit INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL);
    INSERT INTO tenants(id,name,created_at) VALUES('default','Default','2026-01-01T00:00:00Z');
    CREATE TABLE providers(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, tenant_id TEXT NOT NULL DEFAULT '',
      kind TEXT NOT NULL, base_url TEXT NOT NULL, api_key_env TEXT NOT NULL DEFAULT '', api_key TEXT NOT NULL DEFAULT '',
      model TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 100, rpm INTEGER NOT NULL DEFAULT 0, rpd INTEGER NOT NULL DEFAULT 0,
      tpm INTEGER NOT NULL DEFAULT 0, workers INTEGER NOT NULL DEFAULT 0, reset_tz TEXT NOT NULL DEFAULT 'UTC',
      json_mode INTEGER, system_role INTEGER, disabled INTEGER NOT NULL DEFAULT 0, UNIQUE(tenant_id, name));
    """)
    db.commit(); db.close()
    st = SQLStore(path)
    for t, cols in GOLDEN.items():
        if t in ("tenants", "providers", "history", "voices"):
            assert set(cols) <= set(_cols(st._db, t)), t
    t = st.tenant_by_id("default")
    assert t is not None and t.pool_only_cap is False and t.no_history is False


@pytest.mark.parametrize("pragma,expect", [("journal_mode", "wal"), ("busy_timeout", 5000)])
def test_file_database_uses_wal_and_busy_timeout(tmp_path, pragma, expect):
    db = SQLStore(str(tmp_path / "x.db"))._db
    assert db.execute(f"PRAGMA {pragma}").fetchone()[0] == expect


def test_knowledge_tables_live_in_the_same_file(tmp_path):
    from airouter import rag, router
    from airouter.store import open_sqlite_store
    st, _ = open_sqlite_store(str(tmp_path / "a.db"))
    rag.new(router.new(router.Options(store=st))).create_kb("default", "Docs")
    st.close()
    db = sqlite3.connect(tmp_path / "a.db")
    assert db.execute("SELECT id, tenant_id FROM rag_kbs").fetchall() == [("docs", "default")]
    assert _cols(db, "rag_kbs") == ["tenant_id", "id", "name", "provider", "model", "dims", "chunk_tokens", "rev",
                                    "created_ns", "vstore"]
    assert _cols(db, "rag_docs") == ["id", "tenant_id", "kb_id", "name", "kind", "bytes", "hash", "chunks", "created_ns",
                                     "meta", "source"]
    assert _cols(db, "rag_chunks") == ["id", "tenant_id", "kb_id", "doc_id", "ord", "text", "page", "section", "tokens", "vec"]
