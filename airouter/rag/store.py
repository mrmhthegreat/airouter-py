"""Where knowledge bases are kept: in the router's SQLite file, or in memory."""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator, Optional

from .base import KB, Chunk, Doc, ExistsError, NotFoundError, Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS rag_kbs(
  tenant_id TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', dims INTEGER NOT NULL DEFAULT 0,
  chunk_tokens INTEGER NOT NULL DEFAULT 0, rev INTEGER NOT NULL DEFAULT 0, created_ns INTEGER NOT NULL,
  PRIMARY KEY(tenant_id, id));
CREATE TABLE IF NOT EXISTS rag_docs(
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kb_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
  bytes INTEGER NOT NULL, hash TEXT NOT NULL, chunks INTEGER NOT NULL, created_ns INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS rag_docs_kb ON rag_docs(tenant_id, kb_id);
CREATE TABLE IF NOT EXISTS rag_chunks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, kb_id TEXT NOT NULL, doc_id TEXT NOT NULL,
  ord INTEGER NOT NULL, text TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 0, section TEXT NOT NULL DEFAULT '',
  tokens INTEGER NOT NULL DEFAULT 0, vec BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS rag_chunks_kb ON rag_chunks(tenant_id, kb_id);
CREATE INDEX IF NOT EXISTS rag_chunks_doc ON rag_chunks(doc_id);
"""
_ADDED = (  # columns added later; each is added once
    ("rag_docs", "meta"), ("rag_docs", "source"), ("rag_kbs", "vstore"),
)
_KB_COLS = """k.id,k.name,k.provider,k.model,k.dims,k.chunk_tokens,k.rev,k.created_ns,k.vstore,
 (SELECT COUNT(*) FROM rag_docs d WHERE d.tenant_id=k.tenant_id AND d.kb_id=k.id),
 (SELECT COUNT(*) FROM rag_chunks c WHERE c.tenant_id=k.tenant_id AND c.kb_id=k.id)"""


def _meta(s: str) -> dict[str, str]:
    try:
        d = json.loads(s) if s else {}
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


class SQLStore(Store):
    """Keeps knowledge bases in tables of their own (prefixed ``rag_``) in the router's SQLite database."""

    def __init__(self, db: sqlite3.Connection, lock: "threading.RLock") -> None:
        self._db, self._mu = db, lock
        with self._mu:
            db.executescript(SCHEMA)
            for table, col in _ADDED:
                if col not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            db.commit()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._mu:
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    @staticmethod
    def _need(cur: sqlite3.Cursor) -> None:
        if cur.rowcount == 0:
            raise NotFoundError()

    def create_kb(self, kb: KB) -> None:
        try:
            with self._tx() as db:
                db.execute("INSERT INTO rag_kbs(tenant_id,id,name,provider,model,dims,chunk_tokens,rev,created_ns,vstore) "
                           "VALUES(?,?,?,?,?,?,?,0,?,?)", (kb.tenant_id, kb.id, kb.name, kb.provider, kb.model, kb.dims,
                                                           kb.chunk_tokens, kb.created_ns, kb.backend))
        except sqlite3.IntegrityError:
            raise ExistsError(f"a knowledge base {kb.id!r} already exists") from None

    @staticmethod
    def _kb(r, tenant: str) -> KB:
        return KB(id=r[0], tenant_id=tenant, name=r[1], provider=r[2], model=r[3], dims=r[4], chunk_tokens=r[5],
                  rev=r[6], created_ns=r[7], backend=r[8], docs=r[9], chunks=r[10])

    def get_kb(self, tenant: str, id: str) -> KB:
        with self._mu:
            r = self._db.execute(f"SELECT {_KB_COLS} FROM rag_kbs k WHERE k.tenant_id=? AND k.id=?",
                                 (tenant, id)).fetchone()
        if r is None:
            raise NotFoundError()
        return self._kb(r, tenant)

    def list_kbs(self, tenant: str) -> list[KB]:
        with self._mu:
            rows = self._db.execute(f"SELECT {_KB_COLS} FROM rag_kbs k WHERE k.tenant_id=? ORDER BY k.created_ns, k.id",
                                    (tenant,)).fetchall()
        return [self._kb(r, tenant) for r in rows]

    def delete_kb(self, tenant: str, id: str) -> None:
        with self._tx() as db:
            self._need(db.execute("DELETE FROM rag_kbs WHERE tenant_id=? AND id=?", (tenant, id)))
            db.execute("DELETE FROM rag_chunks WHERE tenant_id=? AND kb_id=?", (tenant, id))
            db.execute("DELETE FROM rag_docs WHERE tenant_id=? AND kb_id=?", (tenant, id))

    def add_doc(self, tenant: str, kb: str, d: Doc, chunks: list[Chunk], replace_id: str = "",
                pin: Optional[tuple[str, str, int]] = None) -> None:
        with self._tx() as db:
            self._need(db.execute("UPDATE rag_kbs SET rev=rev+1 WHERE tenant_id=? AND id=?", (tenant, kb)))
            if pin:
                db.execute("UPDATE rag_kbs SET provider=?, model=?, dims=? WHERE tenant_id=? AND id=?", (*pin, tenant, kb))
            if replace_id:
                db.execute("DELETE FROM rag_chunks WHERE tenant_id=? AND kb_id=? AND doc_id=?", (tenant, kb, replace_id))
                db.execute("DELETE FROM rag_docs WHERE tenant_id=? AND kb_id=? AND id=?", (tenant, kb, replace_id))
            db.execute("INSERT INTO rag_docs(id,tenant_id,kb_id,name,kind,bytes,hash,chunks,created_ns,meta,source) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (d.id, tenant, kb, d.name, d.kind, d.bytes, d.hash, len(chunks), d.created_ns,
                        json.dumps(d.meta) if d.meta else "", d.source))
            for c in chunks:
                cur = db.execute("INSERT INTO rag_chunks(tenant_id,kb_id,doc_id,ord,text,page,section,tokens,vec) "
                                 "VALUES(?,?,?,?,?,?,?,?,?)",
                                 (tenant, kb, d.id, c.ord, c.text, c.page, c.section, c.tokens, c.vec))
                c.id = cur.lastrowid or 0

    def list_docs(self, tenant: str, kb: str) -> list[Doc]:
        self.rev(tenant, kb)
        with self._mu:
            rows = self._db.execute("SELECT id,name,kind,bytes,hash,chunks,created_ns,meta,source FROM rag_docs "
                                    "WHERE tenant_id=? AND kb_id=? ORDER BY created_ns DESC, id", (tenant, kb)).fetchall()
        return [Doc(id=r[0], kb_id=kb, tenant_id=tenant, name=r[1], kind=r[2], bytes=r[3], hash=r[4], chunks=r[5],
                    created_ns=r[6], meta=_meta(r[7]), source=r[8]) for r in rows]

    def delete_doc(self, tenant: str, kb: str, doc: str) -> None:
        with self._tx() as db:
            self._need(db.execute("DELETE FROM rag_docs WHERE tenant_id=? AND kb_id=? AND id=?", (tenant, kb, doc)))
            db.execute("DELETE FROM rag_chunks WHERE tenant_id=? AND kb_id=? AND doc_id=?", (tenant, kb, doc))
            db.execute("UPDATE rag_kbs SET rev=rev+1 WHERE tenant_id=? AND id=?", (tenant, kb))

    def rev(self, tenant: str, kb: str) -> int:
        with self._mu:
            r = self._db.execute("SELECT rev FROM rag_kbs WHERE tenant_id=? AND id=?", (tenant, kb)).fetchone()
        if r is None:
            raise NotFoundError()
        return int(r[0])

    def load(self, tenant: str, kb: str) -> tuple[list[Chunk], int]:
        with self._mu:
            rev = self.rev(tenant, kb)
            rows = self._db.execute(
                "SELECT c.id,c.doc_id,COALESCE(d.name,''),c.ord,c.text,c.page,c.section,c.tokens,c.vec,COALESCE(d.meta,'') "
                "FROM rag_chunks c LEFT JOIN rag_docs d ON d.id=c.doc_id WHERE c.tenant_id=? AND c.kb_id=? ORDER BY c.id",
                (tenant, kb)).fetchall()
        metas: dict[str, dict[str, str]] = {}  # one decoded map per document
        out = []
        for r in rows:
            if r[1] not in metas:
                metas[r[1]] = _meta(r[9])
            out.append(Chunk(id=r[0], doc_id=r[1], doc_name=r[2], ord=r[3], text=r[4], page=r[5], section=r[6],
                             tokens=r[7], vec=bytes(r[8] or b""), meta=metas[r[1]]))
        return out, rev

    def replace_vectors(self, tenant: str, kb: str, provider: str, model: str, dims: int, vecs: dict[int, bytes]) -> None:
        with self._tx() as db:
            self._need(db.execute("UPDATE rag_kbs SET provider=?, model=?, dims=?, rev=rev+1 WHERE tenant_id=? AND id=?",
                                  (provider, model, dims, tenant, kb)))
            db.executemany("UPDATE rag_chunks SET vec=? WHERE id=? AND tenant_id=? AND kb_id=?",
                           [(v, i, tenant, kb) for i, v in vecs.items()])


class MemoryStore(Store):
    """Keeps everything in memory (used with the router's memory store, and in tests)."""

    def __init__(self) -> None:
        self._mu = threading.RLock()
        self._kbs: dict[tuple[str, str], KB] = {}
        self._docs: dict[tuple[str, str], dict[str, Doc]] = {}
        self._chunks: dict[tuple[str, str], list[Chunk]] = {}
        self._next = 0

    def _get(self, tenant: str, id: str) -> KB:
        kb = self._kbs.get((tenant, id))
        if kb is None:
            raise NotFoundError()
        return kb

    def create_kb(self, kb: KB) -> None:
        with self._mu:
            k = (kb.tenant_id, kb.id)
            if k in self._kbs:
                raise ExistsError(f"a knowledge base {kb.id!r} already exists")
            self._kbs[k], self._docs[k], self._chunks[k] = dataclasses.replace(kb), {}, []

    def get_kb(self, tenant: str, id: str) -> KB:
        with self._mu:
            return dataclasses.replace(self._get(tenant, id), docs=len(self._docs[(tenant, id)]),
                                       chunks=len(self._chunks[(tenant, id)]))

    def list_kbs(self, tenant: str) -> list[KB]:
        with self._mu:
            out = [self.get_kb(t, i) for t, i in self._kbs if t == tenant]
        return sorted(out, key=lambda k: (k.created_ns, k.id))

    def delete_kb(self, tenant: str, id: str) -> None:
        with self._mu:
            self._get(tenant, id)
            for m in (self._kbs, self._docs, self._chunks):
                m.pop((tenant, id), None)  # type: ignore[attr-defined]

    def _drop(self, k: tuple[str, str], doc: str) -> None:
        self._docs[k].pop(doc, None)
        self._chunks[k] = [c for c in self._chunks[k] if c.doc_id != doc]

    def add_doc(self, tenant: str, kb: str, d: Doc, chunks: list[Chunk], replace_id: str = "",
                pin: Optional[tuple[str, str, int]] = None) -> None:
        with self._mu:
            x, k = self._get(tenant, kb), (tenant, kb)
            if pin:
                x.provider, x.model, x.dims = pin
            if replace_id:
                self._drop(k, replace_id)
            self._docs[k][d.id] = dataclasses.replace(d, kb_id=kb, tenant_id=tenant, chunks=len(chunks))
            for c in chunks:
                self._next += 1
                c.id = self._next
                self._chunks[k].append(dataclasses.replace(c, doc_id=d.id, doc_name=d.name, meta=dict(d.meta)))
            x.rev += 1

    def list_docs(self, tenant: str, kb: str) -> list[Doc]:
        with self._mu:
            self._get(tenant, kb)
            return sorted(self._docs[(tenant, kb)].values(), key=lambda d: (-d.created_ns, d.id))

    def delete_doc(self, tenant: str, kb: str, doc: str) -> None:
        with self._mu:
            x = self._get(tenant, kb)
            if doc not in self._docs[(tenant, kb)]:
                raise NotFoundError()
            self._drop((tenant, kb), doc)
            x.rev += 1

    def rev(self, tenant: str, kb: str) -> int:
        with self._mu:
            return self._get(tenant, kb).rev

    def load(self, tenant: str, kb: str) -> tuple[list[Chunk], int]:
        with self._mu:
            x = self._get(tenant, kb)
            return [dataclasses.replace(c) for c in self._chunks[(tenant, kb)]], x.rev

    def replace_vectors(self, tenant: str, kb: str, provider: str, model: str, dims: int, vecs: dict[int, bytes]) -> None:
        with self._mu:
            x = self._get(tenant, kb)
            for c in self._chunks[(tenant, kb)]:
                c.vec = vecs.get(c.id, c.vec)
            x.provider, x.model, x.dims = provider, model, dims
            x.rev += 1
