"""Persistence layer for airouter.

Provides:

* :class:`Store` — the persistence interface used by the router. Methods
  correspond to what the router actually needs (tenants, providers, pauses,
  usage). If you want Postgres or Redis, implement this interface.
* :class:`MemoryStore` — in-process implementation for tests / one-shot CLI
  runs.
* :class:`SQLStore` — SQLite-backed implementation using the stdlib
  :mod:`sqlite3` module.
* :class:`EncryptedStore` — wraps any store and transparently encrypts
  provider API keys at rest with AES-256-GCM.
* :func:`new_api_key` / :func:`hash_key` / :func:`master_secret` — the
  key-management helpers.

How secrets are kept:

* Tenant API keys (``air_...``) are random 192-bit tokens. Only their SHA-256
  hash is stored; the key itself is shown once and cannot be recovered.
* Provider API keys (Groq, Gemini, ...) must be sent upstream, so they cannot
  be hashed. They are encrypted with AES-256-GCM before they reach the
  database and decrypted in memory.
* The master secret comes from ``$AIROUTER_SECRET``, or (if unset) from a
  ``0600`` key file created next to the database.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from typing import Optional

from .types import (
    Attempt,
    AttachmentResult,
    ContextSummary,
    ConversationSummary,
    ErrNotFound,
    HistoryDelete,
    HistoryEntry,
    HistoryQuery,
    Message,
    ProviderConfig,
    Tenant,
    VoiceRecord,
    parse_iso,
)

DEFAULT_HISTORY_LIMIT = 50
MAX_HISTORY_LIMIT = 200


def clamp_limit(n: int) -> int:
    if n <= 0:
        return DEFAULT_HISTORY_LIMIT
    return min(n, MAX_HISTORY_LIMIT)


def parse_cursor(c: str) -> Optional[tuple[int, str]]:
    """Read ``"<unix-nanoseconds>:<id>"``; None when malformed."""
    i = (c or "").find(":")
    if i <= 0:
        return None
    try:
        return int(c[:i]), c[i + 1:]
    except ValueError:
        return None


def make_cursor(e: HistoryEntry) -> str:
    return f"{e.created_ns}:{e.id}"


def _history_matches(e: HistoryEntry, q: HistoryQuery) -> bool:
    if q.tenant_id and e.tenant_id != q.tenant_id:
        return False
    if q.kind and e.kind != q.kind:
        return False
    if q.provider and e.provider != q.provider:
        return False
    if q.model and e.model != q.model:
        return False
    if q.conversation_id and e.conversation_id != q.conversation_id:
        return False
    if q.status and e.status != q.status:
        return False
    if q.since_ns and e.created_ns < q.since_ns:
        return False
    if q.until_ns and e.created_ns >= q.until_ns:
        return False
    if q.search:
        needle = q.search.lower()
        if needle not in (e.prompt + "\n" + e.system + "\n" + e.response).lower():
            return False
    return True

# ---------------------------------------------------------------------------
# Key management helpers
# ---------------------------------------------------------------------------


def new_api_key() -> tuple[str, str]:
    """Return a new random tenant key and its SHA-256 hash.

    The key format is ``air_<48 hex chars>`` — the ``air_`` prefix lets users
    grep for leaked keys in logs.
    """
    key = "air_" + secrets.token_hex(24)
    return key, hash_key(key)


def hash_key(key: str) -> str:
    """SHA-256 hex hash of a tenant key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Store interface
# ---------------------------------------------------------------------------


class Store(ABC):
    """The persistence interface used by the router."""

    # ---- Tenants ---------------------------------------------------------
    @abstractmethod
    def create_tenant(self, t: Tenant, key_hash: str) -> None:
        """Add a tenant with the hash of its key."""
    @abstractmethod
    def tenant_by_id(self, id: str) -> Optional[Tenant]:
        """The tenant, or None."""
    @abstractmethod
    def tenant_by_key_hash(self, hash: str) -> Optional[Tenant]:
        """The tenant whose key has this hash, or None."""
    @abstractmethod
    def list_tenants(self) -> list[Tenant]:
        """Every tenant."""
    @abstractmethod
    def update_tenant_profile(self, id: str, name: str, tz: str) -> None:
        """Change the name and time zone of a tenant."""
    @abstractmethod
    def update_tenant_key_hash(self, id: str, key_hash: str) -> None:
        """Replace the hash of a tenant's key; the old key stops working."""
    @abstractmethod
    def update_tenant_cap(self, id: str, daily_limit: int, pool_only: bool, disabled: bool) -> None:
        """Change the daily request cap and what it counts; can disable the tenant. ErrNotFound if missing."""
    @abstractmethod
    def tenant_pool_day_usage(self, tenant_id: str, day: str) -> int:
        """Requests that shared-pool providers served successfully for the tenant on that day.

        Failed attempts are not counted, so a provider outage does not use up the cap.
        """

    # ---- History ---------------------------------------------------------
    @abstractmethod
    def add_history(self, e: HistoryEntry) -> None:
        """Save one request and its result."""
    @abstractmethod
    def list_history(self, q: HistoryQuery) -> tuple[list[HistoryEntry], str]:
        """Entries newest first, plus a cursor for the next page ("" = no more)."""
    @abstractmethod
    def get_history(self, tenant_id: str, id: str) -> Optional[HistoryEntry]:
        """One entry; tenant_id "" matches any tenant. None when not found."""
    @abstractmethod
    def delete_history(self, tenant_id: str, d: HistoryDelete) -> int:
        """Remove entries of ONE tenant; returns how many."""
    @abstractmethod
    def purge_history_before(self, ns: int) -> int:
        """Remove entries of every tenant older than ``ns`` (retention)."""
    @abstractmethod
    def list_conversations(self, tenant_id: str, limit: int = 0) -> list[ConversationSummary]:
        """A tenant's conversations, the most recent first."""
    @abstractmethod
    def set_tenant_history(self, tenant_id: str, off: bool) -> None:
        """Turn history saving off (True) or on (False) for a tenant."""
    @abstractmethod
    def set_provider_caps(self, id: int, caps: list[str], source: str) -> None:
        """Store a model's capabilities and where they came from."""

    # Rolling summaries of long conversations. A Store of your own only needs them for context_mode "summary".
    def get_context_summary(self, tenant_id: str, conversation_id: str) -> Optional[ContextSummary]:
        """The saved summary of a conversation; None when there is none."""
        return None

    def save_context_summary(self, s: ContextSummary) -> None:
        """Insert or replace the summary of a conversation."""
        raise NotImplementedError("this store does not keep conversation summaries")

    def delete_context_summary(self, tenant_id: str, conversation_id: str) -> None:
        """Remove a conversation's summary (no error when there is none)."""

    def sqlite(self) -> Optional[tuple[sqlite3.Connection, "threading.RLock"]]:
        """The SQLite connection and its lock, so knowledge bases can live in the same file.
        None when the store is not backed by SQLite."""
        return None

    # ---- Voices ----------------------------------------------------------
    @abstractmethod
    def save_voice(self, v: VoiceRecord) -> None:
        """Insert or replace the record of a cloned voice."""
    @abstractmethod
    def voice_by_id(self, voice_id: str) -> Optional[VoiceRecord]:
        """The record of a cloned voice, or None."""
    @abstractmethod
    def list_voices(self, tenant_id: str = "") -> list[VoiceRecord]:
        """Cloned voices of one tenant, or of every tenant ("")."""
    @abstractmethod
    def delete_voice(self, voice_id: str) -> None:
        """Remove the record of a cloned voice."""
    @abstractmethod
    def set_voice_shared(self, voice_id: str, shared: bool) -> None:
        """Let every tenant use a voice, or make it private again."""

    # ---- Providers -------------------------------------------------------
    @abstractmethod
    def save_provider(self, p: ProviderConfig) -> None:
        """Insert a provider (id 0; the new id is set on it) or update it."""
    @abstractmethod
    def list_providers(self) -> list[ProviderConfig]:
        """Every provider."""
    @abstractmethod
    def delete_provider(self, id: int) -> None:
        """Remove a provider."""

    # ---- Pauses ----------------------------------------------------------
    # A pause survives restarts and separate CLI runs: a provider that hit
    # its daily limit stays skipped until reset, even if the process restarts.
    @abstractmethod
    def set_pause(self, provider_id: int, until: float, reason: str) -> None:
        """Skip a provider until a time (unix seconds; 0 = no pause)."""
    @abstractmethod
    def get_pause(self, provider_id: int) -> tuple[float, str]:
        """Until when a provider is paused, and why."""

    # ---- Usage -----------------------------------------------------------
    @abstractmethod
    def add_usage(self, tenant_id: str, provider_id: int, day: str,
                  requests: int, tokens: int, errs: int) -> None:
        """Add to the counters of a tenant and provider for a day."""
    @abstractmethod
    def provider_day_usage(self, provider_id: int, day: str) -> tuple[int, int]:
        """(requests, tokens) of a provider on a day, all tenants together."""
    @abstractmethod
    def tenant_provider_usage(self, tenant_id: str, provider_id: int,
                              day: str) -> tuple[int, int, int]:
        """(requests, tokens, errors) of a tenant with one provider on a day."""
    @abstractmethod
    def tenant_day_usage(self, tenant_id: str, day: str) -> int:
        """Requests of a tenant on a day, all providers together."""

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# In-memory implementation
# ---------------------------------------------------------------------------


class MemoryStore(Store):
    """In-process implementation of :class:`Store`."""

    def __init__(self) -> None:
        self._mu = threading.RLock()
        self._tenants: dict[str, Tenant] = {}
        self._hashes: dict[str, str] = {}                # hash -> tenant id
        self._providers: dict[int, ProviderConfig] = {}
        self._next_id = 0
        self._usage: dict[tuple[str, int, str], tuple[int, int, int]] = {}
        self._pauses: dict[int, tuple[float, str]] = {}
        self._voices: dict[str, VoiceRecord] = {}
        self._history: list[HistoryEntry] = []
        self._summaries: dict[tuple[str, str], ContextSummary] = {}

    # context summaries
    def get_context_summary(self, tenant_id: str, conversation_id: str) -> Optional[ContextSummary]:
        with self._mu:
            s = self._summaries.get((tenant_id, conversation_id))
            return dataclasses.replace(s) if s else None

    def save_context_summary(self, s: ContextSummary) -> None:
        with self._mu:
            self._summaries[(s.tenant_id, s.conversation_id)] = dataclasses.replace(
                s, updated_ns=s.updated_ns or time.time_ns())

    def delete_context_summary(self, tenant_id: str, conversation_id: str) -> None:
        with self._mu:
            self._summaries.pop((tenant_id, conversation_id), None)

    def update_tenant_cap(self, id: str, daily_limit: int, pool_only: bool, disabled: bool) -> None:
        with self._mu:
            t = self._tenants.get(id)
            if t is None:
                raise ErrNotFound()
            t.daily_request_limit, t.pool_only_cap, t.disabled = daily_limit, pool_only, disabled

    def tenant_pool_day_usage(self, tenant_id: str, day: str) -> int:
        with self._mu:
            n = 0
            for (tid, pid, d), (req, _tok, errs) in self._usage.items():
                if tid != tenant_id or d != day:
                    continue
                prov = self._providers.get(pid)
                if prov is None or prov.tenant_id != "":
                    continue
                n += max(0, req - errs)
            return n

    # history
    def add_history(self, e: HistoryEntry) -> None:
        with self._mu:
            if not e.created_ns:
                e = dataclasses.replace(e, created_ns=time.time_ns())
            self._history.append(e)

    def _sorted_history(self) -> list[HistoryEntry]:
        return sorted(self._history, key=lambda e: (e.created_ns, e.id), reverse=True)

    def list_history(self, q: HistoryQuery) -> tuple[list[HistoryEntry], str]:
        with self._mu:
            limit = clamp_limit(q.limit)
            cur = parse_cursor(q.cursor)
            out: list[HistoryEntry] = []
            nxt = ""
            for e in self._sorted_history():
                if not _history_matches(e, q):
                    continue
                if cur and not (e.created_ns < cur[0] or (e.created_ns == cur[0] and e.id < cur[1])):
                    continue
                if len(out) == limit:
                    nxt = make_cursor(out[-1])
                    break
                out.append(e)
            return out, nxt

    def get_history(self, tenant_id: str, id: str) -> Optional[HistoryEntry]:
        with self._mu:
            for e in self._history:
                if e.id == id and (not tenant_id or e.tenant_id == tenant_id):
                    return e
            return None

    def delete_history(self, tenant_id: str, d: HistoryDelete) -> int:
        with self._mu:
            ids = set(d.ids)
            kept: list[HistoryEntry] = []
            n = 0
            for e in self._history:
                hit = e.tenant_id == tenant_id and (
                    d.all or e.id in ids
                    or (d.conversation_id and e.conversation_id == d.conversation_id)
                    or (d.before_ns and e.created_ns < d.before_ns))
                if hit:
                    n += 1
                else:
                    kept.append(e)
            self._history = kept
            for k, c in list(self._summaries.items()):  # a summary holds conversation text: it goes too
                if c.tenant_id == tenant_id and (
                        d.all or (d.conversation_id and c.conversation_id == d.conversation_id)
                        or (d.before_ns and c.updated_ns < d.before_ns)):
                    del self._summaries[k]
            return n

    def purge_history_before(self, ns: int) -> int:
        with self._mu:
            before = len(self._history)
            self._history = [e for e in self._history if e.created_ns >= ns]
            self._summaries = {k: c for k, c in self._summaries.items() if c.updated_ns >= ns}
            return before - len(self._history)

    def list_conversations(self, tenant_id: str, limit: int = 0) -> list[ConversationSummary]:
        with self._mu:
            by: dict[str, ConversationSummary] = {}
            for e in self._sorted_history():  # newest first
                if e.tenant_id != tenant_id or not e.conversation_id:
                    continue
                c = by.get(e.conversation_id)
                if c is None:
                    by[e.conversation_id] = ConversationSummary(
                        e.conversation_id, 1, e.created_ns, e.created_ns, e.provider, e.model, e.prompt)
                    continue
                c.entries += 1
                c.first_ns = e.created_ns  # newest first: the last one seen is the oldest
                c.title = e.prompt
            out = sorted(by.values(), key=lambda c: c.last_ns, reverse=True)
            return out[:clamp_limit(limit)]

    def set_tenant_history(self, tenant_id: str, off: bool) -> None:
        with self._mu:
            t = self._tenants.get(tenant_id)
            if t is None:
                raise ErrNotFound()
            t.no_history = off

    def set_provider_caps(self, id: int, caps: list[str], source: str) -> None:
        with self._mu:
            p = self._providers.get(id)
            if p is None:
                raise ErrNotFound()
            p.caps, p.caps_source = list(caps), source

    # voices
    def save_voice(self, v: VoiceRecord) -> None:
        with self._mu:
            old = self._voices.get(v.voice_id)
            self._voices[v.voice_id] = dataclasses.replace(v, shared=old.shared if old else v.shared,
                                                          created_at=old.created_at if old else v.created_at)

    def voice_by_id(self, voice_id: str) -> Optional[VoiceRecord]:
        with self._mu:
            v = self._voices.get(voice_id)
            return dataclasses.replace(v) if v else None

    def list_voices(self, tenant_id: str = "") -> list[VoiceRecord]:
        with self._mu:
            out = [dataclasses.replace(v) for v in self._voices.values() if not tenant_id or v.tenant_id == tenant_id]
        out.sort(key=lambda v: (v.created_at, v.voice_id))
        return out

    def delete_voice(self, voice_id: str) -> None:
        with self._mu:
            self._voices.pop(voice_id, None)

    def set_voice_shared(self, voice_id: str, shared: bool) -> None:
        with self._mu:
            v = self._voices.get(voice_id)
            if v is None:
                raise ErrNotFound()
            v.shared = shared

    def create_tenant(self, t: Tenant, key_hash: str) -> None:
        with self._mu:
            if t.id in self._tenants:
                raise ValueError(f"tenant {t.id!r} already exists")
            if not t.created_at:
                t.created_at = time.time()
            self._tenants[t.id] = t
            self._hashes[key_hash] = t.id

    def update_tenant_profile(self, id: str, name: str, tz: str) -> None:
        with self._mu:
            t = self._tenants.get(id)
            if t is None:
                raise ErrNotFound()
            t.name = name
            t.tz = tz

    def update_tenant_key_hash(self, id: str, key_hash: str) -> None:
        with self._mu:
            if id not in self._tenants:
                raise ErrNotFound()
            # remove old hashes pointing at this tenant
            for h, tid in list(self._hashes.items()):
                if tid == id:
                    self._hashes.pop(h, None)
            self._hashes[key_hash] = id

    def tenant_by_id(self, id: str) -> Optional[Tenant]:
        with self._mu:
            t = self._tenants.get(id)
            return Tenant(**t.__dict__) if t else None  # copy

    def tenant_by_key_hash(self, hash: str) -> Optional[Tenant]:
        with self._mu:
            id = self._hashes.get(hash)
        if not id:
            return None
        return self.tenant_by_id(id)

    def list_tenants(self) -> list[Tenant]:
        with self._mu:
            out = [Tenant(**t.__dict__) for t in self._tenants.values()]
        out.sort(key=lambda t: t.id)
        return out

    def save_provider(self, p: ProviderConfig) -> None:
        with self._mu:
            for q in self._providers.values():
                if q.name == p.name and q.tenant_id == p.tenant_id and q.id != p.id:
                    raise ValueError(f"provider {p.name!r} already exists")
            if p.id == 0:
                self._next_id += 1
                p.id = self._next_id
            # Capabilities are kept when the incoming config does not specify any (empty source),
            # so re-saving a model never wipes what a person set or discovery found.
            old = self._providers.get(p.id)
            if old is not None and not p.caps_source:
                p.caps, p.caps_source = list(old.caps), old.caps_source
            # store a shallow copy so callers can't mutate stored state
            self._providers[p.id] = _copy_provider(p)

    def list_providers(self) -> list[ProviderConfig]:
        with self._mu:
            out = [_copy_provider(p) for p in self._providers.values()]
        out.sort(key=lambda p: p.id)
        return out

    def delete_provider(self, id: int) -> None:
        with self._mu:
            self._providers.pop(id, None)

    def add_usage(self, tenant_id: str, provider_id: int, day: str,
                  requests: int, tokens: int, errs: int) -> None:
        with self._mu:
            k = (tenant_id, provider_id, day)
            r, t, e = self._usage.get(k, (0, 0, 0))
            self._usage[k] = (r + requests, t + tokens, e + errs)

    def provider_day_usage(self, provider_id: int, day: str) -> tuple[int, int]:
        with self._mu:
            r = t = 0
            for (tid, pid, d), (req, tok, _) in self._usage.items():
                if pid == provider_id and d == day:
                    r += req
                    t += tok
            return r, t

    def tenant_provider_usage(self, tenant_id: str, provider_id: int,
                              day: str) -> tuple[int, int, int]:
        with self._mu:
            return self._usage.get((tenant_id, provider_id, day), (0, 0, 0))

    def tenant_day_usage(self, tenant_id: str, day: str) -> int:
        with self._mu:
            n = 0
            for (tid, _pid, d), (req, _, _) in self._usage.items():
                if tid == tenant_id and d == day:
                    n += req
            return n

    def set_pause(self, provider_id: int, until: float, reason: str) -> None:
        with self._mu:
            if until <= 0:
                self._pauses.pop(provider_id, None)
            else:
                self._pauses[provider_id] = (until, reason)

    def get_pause(self, provider_id: int) -> tuple[float, str]:
        with self._mu:
            return self._pauses.get(provider_id, (0.0, ""))


def _copy_provider(p: ProviderConfig) -> ProviderConfig:
    """Deep-enough copy: ProviderConfig is a dataclass with simple fields."""
    return dataclasses.replace(p, caps=list(p.caps))


# ---------------------------------------------------------------------------
# SQLite implementation
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, api_key_hash TEXT NOT NULL UNIQUE,
  tz TEXT NOT NULL DEFAULT 'UTC', daily_request_limit INTEGER NOT NULL DEFAULT 0,
  disabled INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS providers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, tenant_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL, base_url TEXT NOT NULL, api_key_env TEXT NOT NULL DEFAULT '', api_key TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 100,
  rpm INTEGER NOT NULL DEFAULT 0, rpd INTEGER NOT NULL DEFAULT 0, tpm INTEGER NOT NULL DEFAULT 0,
  ash INTEGER NOT NULL DEFAULT 0, asd INTEGER NOT NULL DEFAULT 0,
  workers INTEGER NOT NULL DEFAULT 2, reset_tz TEXT NOT NULL DEFAULT 'UTC',
  json_mode INTEGER, system_role INTEGER, disabled INTEGER NOT NULL DEFAULT 0,
  category TEXT NOT NULL DEFAULT 'text',
  UNIQUE(tenant_id, name));
CREATE TABLE IF NOT EXISTS usage(
  tenant_id TEXT NOT NULL, provider_id INTEGER NOT NULL, day TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(tenant_id, provider_id, day));
CREATE INDEX IF NOT EXISTS usage_provider_day ON usage(provider_id, day);
CREATE TABLE IF NOT EXISTS provider_pause(
  provider_id INTEGER PRIMARY KEY, until TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS voices(
  voice_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, provider_id INTEGER NOT NULL,
  name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS voices_tenant ON voices(tenant_id);
CREATE TABLE IF NOT EXISTS history(
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, created_ns INTEGER NOT NULL,
  kind TEXT NOT NULL, conversation_id TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', own INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
  system TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '', response TEXT NOT NULL DEFAULT '',
  tokens INTEGER NOT NULL DEFAULT 0, latency_ms INTEGER NOT NULL DEFAULT 0, truncated INTEGER NOT NULL DEFAULT 0,
  data TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS history_tenant_time ON history(tenant_id, created_ns DESC);
CREATE INDEX IF NOT EXISTS history_conv ON history(tenant_id, conversation_id, created_ns);
CREATE TABLE IF NOT EXISTS context_summaries(
  tenant_id TEXT NOT NULL, conversation_id TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
  covers_until TEXT NOT NULL DEFAULT '', turns INTEGER NOT NULL DEFAULT 0, updated_ns INTEGER NOT NULL,
  PRIMARY KEY(tenant_id, conversation_id));
"""

_TENANT_COLS = "id,name,tz,daily_request_limit,pool_only_cap,disabled,created_at,no_history"
_VOICE_COLS = "voice_id,tenant_id,provider_id,name,description,created_at,shared"
_HISTORY_COLS = ("id,tenant_id,created_ns,kind,conversation_id,provider,model,own,status,error,"
                 "system,prompt,response,tokens,latency_ms,truncated,data")


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLStore(Store):
    """SQLite-backed implementation of :class:`Store`."""

    def __init__(self, path: str) -> None:
        # check_same_thread=False lets the router call from any worker thread.
        # We guard writes with our own lock so SQLite sees one writer at a time.
        self._path = path
        self._mu = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
        self._db.row_factory = sqlite3.Row
        if path not in ("", ":memory:") and not path.startswith("file::memory:"):
            # Several processes (CLI + server + your app) can share one file: WAL lets readers and a
            # writer work at once, and a busy timeout makes a writer wait for the lock instead of failing.
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(SCHEMA)
        self._migrate_columns()

    def _migrate_columns(self) -> None:
        for table, cols in (
            ("providers", (
                ("category", "TEXT NOT NULL DEFAULT 'text'"),
                ("ash", "INTEGER NOT NULL DEFAULT 0"),
                ("asd", "INTEGER NOT NULL DEFAULT 0"),
                ("caps", "TEXT NOT NULL DEFAULT ''"),
                ("caps_source", "TEXT NOT NULL DEFAULT ''"),
            )),
            ("tenants", (
                ("pool_only_cap", "INTEGER NOT NULL DEFAULT 0"),
                ("no_history", "INTEGER NOT NULL DEFAULT 0"),
            )),
            ("voices", (("shared", "INTEGER NOT NULL DEFAULT 0"),)),
        ):
            existing = {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}
            for col, definition in cols:
                if col not in existing:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
        self._db.commit()

    def close(self) -> None:
        with self._mu:
            self._db.close()

    # ---- tenants ---------------------------------------------------------
    def create_tenant(self, t: Tenant, key_hash: str) -> None:
        if not t.created_at:
            t.created_at = time.time()
        with self._mu:
            self._db.execute(
                "INSERT INTO tenants(id,name,api_key_hash,tz,daily_request_limit,pool_only_cap,"
                "disabled,created_at,no_history) VALUES(?,?,?,?,?,?,?,?,?)",
                (t.id, t.name, key_hash, t.tz, t.daily_request_limit, 1 if t.pool_only_cap else 0,
                 1 if t.disabled else 0, _iso(t.created_at), 1 if t.no_history else 0),
            )
            self._db.commit()

    def update_tenant_profile(self, id: str, name: str, tz: str) -> None:
        with self._mu:
            cur = self._db.execute(
                "UPDATE tenants SET name=?, tz=? WHERE id=?", (name, tz, id)
            )
            self._db.commit()
            if cur.rowcount == 0:
                raise ErrNotFound()

    def update_tenant_key_hash(self, id: str, key_hash: str) -> None:
        with self._mu:
            cur = self._db.execute(
                "UPDATE tenants SET api_key_hash=? WHERE id=?", (key_hash, id)
            )
            self._db.commit()
            if cur.rowcount == 0:
                raise ErrNotFound()

    def _scan_tenant(self, row: sqlite3.Row) -> Optional[Tenant]:
        if row is None:
            return None
        return Tenant(
            id=row["id"],
            name=row["name"],
            tz=row["tz"],
            daily_request_limit=row["daily_request_limit"],
            pool_only_cap=bool(row["pool_only_cap"]),
            disabled=bool(row["disabled"]),
            no_history=bool(row["no_history"]),
            created_at=parse_iso(row["created_at"]),
        )

    def tenant_by_id(self, id: str) -> Optional[Tenant]:
        with self._mu:
            row = self._db.execute(
                f"SELECT {_TENANT_COLS} FROM tenants WHERE id=?",
                (id,),
            ).fetchone()
            return self._scan_tenant(row)

    def tenant_by_key_hash(self, hash: str) -> Optional[Tenant]:
        with self._mu:
            row = self._db.execute(
                f"SELECT {_TENANT_COLS} FROM tenants WHERE api_key_hash=?",
                (hash,),
            ).fetchone()
            return self._scan_tenant(row)

    def list_tenants(self) -> list[Tenant]:
        with self._mu:
            rows = self._db.execute(
                f"SELECT {_TENANT_COLS} FROM tenants ORDER BY id"
            ).fetchall()
            return [self._scan_tenant(r) for r in rows]  # type: ignore[list-item]

    # ---- caps / pool usage / history / voices ----------------------------
    def update_tenant_cap(self, id: str, daily_limit: int, pool_only: bool, disabled: bool) -> None:
        with self._mu:
            cur = self._db.execute(
                "UPDATE tenants SET daily_request_limit=?, pool_only_cap=?, disabled=? WHERE id=?",
                (daily_limit, 1 if pool_only else 0, 1 if disabled else 0, id))
            self._db.commit()
            if cur.rowcount == 0:
                raise ErrNotFound()

    def tenant_pool_day_usage(self, tenant_id: str, day: str) -> int:
        with self._mu:
            row = self._db.execute(
                "SELECT COALESCE(SUM(CASE WHEN u.requests > u.errors THEN u.requests - u.errors ELSE 0 END),0) "
                "FROM usage u JOIN providers p ON p.id = u.provider_id "
                "WHERE u.tenant_id=? AND u.day=? AND p.tenant_id=''", (tenant_id, day)).fetchone()
            return int(row[0])

    def add_history(self, e: HistoryEntry) -> None:
        if not e.created_ns:
            e = dataclasses.replace(e, created_ns=time.time_ns())
        data = json.dumps({
            "messages": [m.to_dict() for m in e.messages] or None,
            "attachments": [a.to_dict() for a in e.attachments] or None,
            "attempts": [a.to_dict() for a in e.attempts] or None,
            "metadata": e.metadata or None,
        }, default=str)
        data = json.dumps({k: v for k, v in json.loads(data).items() if v})
        with self._mu:
            self._db.execute(
                f"INSERT INTO history({_HISTORY_COLS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (e.id, e.tenant_id, e.created_ns, e.kind, e.conversation_id, e.provider, e.model,
                 1 if e.own else 0, e.status, e.error, e.system, e.prompt, e.response, e.tokens,
                 e.latency_ms, 1 if e.truncated else 0, data))
            self._db.commit()

    @staticmethod
    def _scan_history(r: sqlite3.Row) -> HistoryEntry:
        e = HistoryEntry(
            id=r["id"], tenant_id=r["tenant_id"], created_ns=r["created_ns"], kind=r["kind"],
            conversation_id=r["conversation_id"], provider=r["provider"], model=r["model"],
            own=bool(r["own"]), status=r["status"], error=r["error"], system=r["system"],
            prompt=r["prompt"], response=r["response"], tokens=r["tokens"],
            latency_ms=r["latency_ms"], truncated=bool(r["truncated"]))
        if r["data"]:
            try:
                d = json.loads(r["data"])
                e.messages = [Message(m.get("role", ""), m.get("content", "")) for m in d.get("messages", [])]
                e.attachments = [AttachmentResult.from_dict(a) for a in d.get("attachments", [])]
                e.attempts = [Attempt(a.get("provider", ""), a.get("error", ""), a.get("status", 0), a.get("kind", ""))
                              for a in d.get("attempts", [])]
                e.metadata = d.get("metadata") or {}
            except (ValueError, TypeError, AttributeError):
                pass  # damaged details: the entry itself is still useful
        return e

    def list_history(self, q: HistoryQuery) -> tuple[list[HistoryEntry], str]:
        where: list[str] = []
        args: list = []

        def add(cond: str, *a) -> None:
            where.append(cond)
            args.extend(a)

        if q.tenant_id:
            add("tenant_id=?", q.tenant_id)
        if q.kind:
            add("kind=?", q.kind)
        if q.provider:
            add("provider=?", q.provider)
        if q.model:
            add("model=?", q.model)
        if q.conversation_id:
            add("conversation_id=?", q.conversation_id)
        if q.status:
            add("status=?", q.status)
        if q.since_ns:
            add("created_ns>=?", q.since_ns)
        if q.until_ns:
            add("created_ns<?", q.until_ns)
        if q.search:
            like = "%" + _like_escape(q.search) + "%"
            add("(prompt LIKE ? ESCAPE '\\' OR response LIKE ? ESCAPE '\\' OR system LIKE ? ESCAPE '\\')", like, like, like)
        cur = parse_cursor(q.cursor)
        if cur:
            add("(created_ns<? OR (created_ns=? AND id<?))", cur[0], cur[0], cur[1])
        limit = clamp_limit(q.limit)
        sql = f"SELECT {_HISTORY_COLS} FROM history"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY created_ns DESC, id DESC LIMIT {int(limit) + 1}"  # nosec B608 - values travel in args
        with self._mu:
            rows = self._db.execute(sql, args).fetchall()
        out = [self._scan_history(r) for r in rows]
        nxt = ""
        if len(out) > limit:
            out = out[:limit]
            nxt = make_cursor(out[-1])
        return out, nxt

    def get_history(self, tenant_id: str, id: str) -> Optional[HistoryEntry]:
        sql, args = f"SELECT {_HISTORY_COLS} FROM history WHERE id=?", [id]
        if tenant_id:
            sql, args = sql + " AND tenant_id=?", args + [tenant_id]
        with self._mu:
            r = self._db.execute(sql, args).fetchone()
        return self._scan_history(r) if r else None

    def delete_history(self, tenant_id: str, d: HistoryDelete) -> int:
        conds: list[str] = []
        args: list = [tenant_id]
        if d.all:
            conds.append("1=1")
        if d.ids:
            conds.append("id IN (" + ",".join("?" * len(d.ids)) + ")")
            args.extend(d.ids)
        if d.conversation_id:
            conds.append("conversation_id=?")
            args.append(d.conversation_id)
        if d.before_ns:
            conds.append("created_ns<?")
            args.append(d.before_ns)
        if not conds:
            return 0
        with self._mu:
            cur = self._db.execute(
                "DELETE FROM history WHERE tenant_id=? AND (" + " OR ".join(conds) + ")", args)  # nosec B608
            # A summary holds conversation text, so it goes with the conversation.
            if d.all:
                self._db.execute("DELETE FROM context_summaries WHERE tenant_id=?", (tenant_id,))
            else:
                if d.conversation_id:
                    self._db.execute("DELETE FROM context_summaries WHERE tenant_id=? AND conversation_id=?",
                                     (tenant_id, d.conversation_id))
                if d.before_ns:
                    self._db.execute("DELETE FROM context_summaries WHERE tenant_id=? AND updated_ns<?",
                                     (tenant_id, d.before_ns))
            self._db.commit()
            return cur.rowcount

    def get_context_summary(self, tenant_id: str, conversation_id: str) -> Optional[ContextSummary]:
        with self._mu:
            r = self._db.execute(
                "SELECT summary, covers_until, turns, updated_ns FROM context_summaries "
                "WHERE tenant_id=? AND conversation_id=?", (tenant_id, conversation_id)).fetchone()
        return ContextSummary(tenant_id, conversation_id, r[0], r[1], r[2], r[3]) if r else None

    def save_context_summary(self, s: ContextSummary) -> None:
        with self._mu:
            self._db.execute(
                "INSERT INTO context_summaries(tenant_id, conversation_id, summary, covers_until, turns, updated_ns) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id, conversation_id) DO UPDATE SET summary=excluded.summary, "
                "covers_until=excluded.covers_until, turns=excluded.turns, updated_ns=excluded.updated_ns",
                (s.tenant_id, s.conversation_id, s.text, s.covers_until, s.turns, s.updated_ns or time.time_ns()))
            self._db.commit()

    def delete_context_summary(self, tenant_id: str, conversation_id: str) -> None:
        with self._mu:
            self._db.execute("DELETE FROM context_summaries WHERE tenant_id=? AND conversation_id=?",
                             (tenant_id, conversation_id))
            self._db.commit()

    def sqlite(self) -> Optional[tuple[sqlite3.Connection, "threading.RLock"]]:
        return self._db, self._mu

    def purge_history_before(self, ns: int) -> int:
        with self._mu:
            cur = self._db.execute("DELETE FROM history WHERE created_ns<?", (ns,))
            self._db.execute("DELETE FROM context_summaries WHERE updated_ns<?", (ns,))
            self._db.commit()
            return cur.rowcount

    def list_conversations(self, tenant_id: str, limit: int = 0) -> list[ConversationSummary]:
        sub = ("(SELECT {col} FROM history x WHERE x.tenant_id=h.tenant_id AND x.conversation_id=h.conversation_id "
               "ORDER BY x.created_ns {dir}, x.id {dir} LIMIT 1)")
        sql = ("SELECT h.conversation_id, COUNT(*), MIN(h.created_ns), MAX(h.created_ns), "
               + sub.format(col="provider", dir="DESC") + ", " + sub.format(col="model", dir="DESC") + ", "
               + sub.format(col="prompt", dir="ASC")
               + " FROM history h WHERE h.tenant_id=? AND h.conversation_id<>'' "
               "GROUP BY h.conversation_id ORDER BY MAX(h.created_ns) DESC LIMIT ?")
        with self._mu:
            rows = self._db.execute(sql, (tenant_id, clamp_limit(limit))).fetchall()
        return [ConversationSummary(r[0], r[1], r[2], r[3], r[4] or "", r[5] or "", r[6] or "") for r in rows]

    def set_tenant_history(self, tenant_id: str, off: bool) -> None:
        with self._mu:
            cur = self._db.execute("UPDATE tenants SET no_history=? WHERE id=?", (1 if off else 0, tenant_id))
            self._db.commit()
            if cur.rowcount == 0:
                raise ErrNotFound()

    def set_provider_caps(self, id: int, caps: list[str], source: str) -> None:
        with self._mu:
            cur = self._db.execute("UPDATE providers SET caps=?, caps_source=? WHERE id=?",
                                   (",".join(caps), source, id))
            self._db.commit()
            if cur.rowcount == 0:
                raise ErrNotFound()

    def save_voice(self, v: VoiceRecord) -> None:
        with self._mu:
            self._db.execute(
                "INSERT INTO voices(voice_id,tenant_id,provider_id,name,description,created_at,shared) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(voice_id) DO UPDATE SET tenant_id=excluded.tenant_id, "
                "provider_id=excluded.provider_id, name=excluded.name, description=excluded.description",
                (v.voice_id, v.tenant_id, v.provider_id, v.name, v.description,
                 _iso(v.created_at or time.time()), 1 if v.shared else 0))
            self._db.commit()

    @staticmethod
    def _scan_voice(r: sqlite3.Row) -> VoiceRecord:
        return VoiceRecord(voice_id=r["voice_id"], tenant_id=r["tenant_id"], provider_id=r["provider_id"],
                           name=r["name"], description=r["description"],
                           created_at=parse_iso(r["created_at"]), shared=bool(r["shared"]))

    def voice_by_id(self, voice_id: str) -> Optional[VoiceRecord]:
        with self._mu:
            r = self._db.execute(f"SELECT {_VOICE_COLS} FROM voices WHERE voice_id=?", (voice_id,)).fetchone()
        return self._scan_voice(r) if r else None

    def list_voices(self, tenant_id: str = "") -> list[VoiceRecord]:
        sql, args = f"SELECT {_VOICE_COLS} FROM voices ORDER BY created_at, voice_id", ()
        if tenant_id:
            sql, args = f"SELECT {_VOICE_COLS} FROM voices WHERE tenant_id=? ORDER BY created_at, voice_id", (tenant_id,)
        with self._mu:
            return [self._scan_voice(r) for r in self._db.execute(sql, args).fetchall()]

    def delete_voice(self, voice_id: str) -> None:
        with self._mu:
            self._db.execute("DELETE FROM voices WHERE voice_id=?", (voice_id,))
            self._db.commit()

    def set_voice_shared(self, voice_id: str, shared: bool) -> None:
        with self._mu:
            cur = self._db.execute("UPDATE voices SET shared=? WHERE voice_id=?", (1 if shared else 0, voice_id))
            self._db.commit()
            if cur.rowcount == 0:
                raise ErrNotFound()

    # ---- providers -------------------------------------------------------
    def save_provider(self, p: ProviderConfig) -> None:
        if not p.category:
            p.category = "text"
        jm = None if p.json_mode is None else (1 if p.json_mode else 0)
        sr = None if p.system_role is None else (1 if p.system_role else 0)
        dis = 1 if p.disabled else 0
        args = (
            p.name, p.tenant_id, p.kind, p.base_url, p.api_key_env, p.api_key, p.model,
            p.priority, p.rpm, p.rpd, p.tpm, p.ash, p.asd, p.workers, p.reset_tz,
            jm, sr, dis, p.category,
        )
        caps = ",".join(p.caps)
        with self._mu:
            if p.id == 0:
                cur = self._db.execute(
                    "INSERT INTO providers(name,tenant_id,kind,base_url,api_key_env,api_key,"
                    "model,priority,rpm,rpd,tpm,ash,asd,workers,reset_tz,json_mode,system_role,"
                    "disabled,category,caps,caps_source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    args + (caps, p.caps_source),
                )
                p.id = cur.lastrowid or 0
            else:
                # Capabilities are kept when the incoming config does not specify any (empty
                # source), so re-saving a model never wipes what a person set or discovery found.
                self._db.execute(
                    "UPDATE providers SET name=?,tenant_id=?,kind=?,base_url=?,api_key_env=?,"
                    "api_key=?,model=?,priority=?,rpm=?,rpd=?,tpm=?,ash=?,asd=?,workers=?,"
                    "reset_tz=?,json_mode=?,system_role=?,disabled=?,category=?,"
                    "caps=CASE WHEN ?='' THEN caps ELSE ? END,"
                    "caps_source=CASE WHEN ?='' THEN caps_source ELSE ? END WHERE id=?",
                    args + (p.caps_source, caps, p.caps_source, p.caps_source, p.id),
                )
            self._db.commit()

    def list_providers(self) -> list[ProviderConfig]:
        with self._mu:
            rows = self._db.execute(
                "SELECT id,name,tenant_id,kind,base_url,api_key_env,api_key,model,priority,"
                "rpm,rpd,tpm,ash,asd,workers,reset_tz,json_mode,system_role,disabled,category,"
                "caps,caps_source FROM providers ORDER BY id"
            ).fetchall()
            out = []
            for r in rows:
                jm = None if r["json_mode"] is None else bool(r["json_mode"])
                sr = None if r["system_role"] is None else bool(r["system_role"])
                cat = r["category"] or "text"
                out.append(ProviderConfig(
                    id=r["id"], name=r["name"], tenant_id=r["tenant_id"], kind=r["kind"],
                    base_url=r["base_url"], api_key_env=r["api_key_env"], api_key=r["api_key"],
                    model=r["model"], priority=r["priority"], rpm=r["rpm"], rpd=r["rpd"],
                    tpm=r["tpm"], ash=r["ash"], asd=r["asd"], workers=r["workers"],
                    reset_tz=r["reset_tz"], json_mode=jm, system_role=sr,
                    disabled=bool(r["disabled"]), category=cat,
                    caps=[c for c in (r["caps"] or "").split(",") if c],
                    caps_source=r["caps_source"] or "",
                ))
            return out

    def delete_provider(self, id: int) -> None:
        with self._mu:
            self._db.execute("DELETE FROM providers WHERE id=?", (id,))
            self._db.commit()

    # ---- pauses ----------------------------------------------------------
    def set_pause(self, provider_id: int, until: float, reason: str) -> None:
        with self._mu:
            if until <= 0:
                self._db.execute("DELETE FROM provider_pause WHERE provider_id=?", (provider_id,))
            else:
                self._db.execute(
                    "INSERT INTO provider_pause(provider_id,until,reason) VALUES(?,?,?) "
                    "ON CONFLICT(provider_id) DO UPDATE SET until=excluded.until, reason=excluded.reason",
                    (provider_id, _iso(until), reason),
                )
            self._db.commit()

    def get_pause(self, provider_id: int) -> tuple[float, str]:
        with self._mu:
            row = self._db.execute(
                "SELECT until, reason FROM provider_pause WHERE provider_id=?",
                (provider_id,),
            ).fetchone()
        if row is None:
            return 0.0, ""
        return parse_iso(row["until"]), row["reason"] or ""

    # ---- usage -----------------------------------------------------------
    def add_usage(self, tenant_id: str, provider_id: int, day: str,
                  requests: int, tokens: int, errs: int) -> None:
        with self._mu:
            self._db.execute(
                "INSERT INTO usage(tenant_id,provider_id,day,requests,tokens,errors) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id,provider_id,day) DO UPDATE "
                "SET requests=requests+excluded.requests, tokens=tokens+excluded.tokens, "
                "errors=errors+excluded.errors",
                (tenant_id, provider_id, day, requests, tokens, errs),
            )
            self._db.commit()

    def provider_day_usage(self, provider_id: int, day: str) -> tuple[int, int]:
        with self._mu:
            row = self._db.execute(
                "SELECT COALESCE(SUM(requests),0), COALESCE(SUM(tokens),0) "
                "FROM usage WHERE provider_id=? AND day=?",
                (provider_id, day),
            ).fetchone()
        return int(row[0] or 0), int(row[1] or 0)

    def tenant_provider_usage(self, tenant_id: str, provider_id: int,
                              day: str) -> tuple[int, int, int]:
        with self._mu:
            row = self._db.execute(
                "SELECT COALESCE(SUM(requests),0), COALESCE(SUM(tokens),0), COALESCE(SUM(errors),0) "
                "FROM usage WHERE tenant_id=? AND provider_id=? AND day=?",
                (tenant_id, provider_id, day),
            ).fetchone()
        return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)

    def tenant_day_usage(self, tenant_id: str, day: str) -> int:
        with self._mu:
            row = self._db.execute(
                "SELECT COALESCE(SUM(requests),0) FROM usage WHERE tenant_id=? AND day=?",
                (tenant_id, day),
            ).fetchone()
        return int(row[0] or 0)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# ---------------------------------------------------------------------------
# EncryptedStore wrapper
# ---------------------------------------------------------------------------

ENC_PREFIX = "enc:v1:"

# Standard AES-GCM nonce length (96 bits = 12 bytes). cryptography's AESGCM
# class does not expose this as an attribute, so we hard-code the standard.
GCM_NONCE_SIZE = 12


def _aead_from_secret(secret: bytes):
    """Build an AES-256-GCM cipher from an arbitrary byte secret.

    The secret is stretched to an AES-256 key with SHA-256, salted with a
    fixed domain string.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = hashlib.sha256(b"airouter/provider-key/v1:" + secret).digest()
    return AESGCM(key)


class EncryptedStore(Store):
    """Wrap any :class:`Store` so provider API keys are encrypted at rest.

    Everything else passes straight through.
    """

    def __init__(self, inner: Store, secret: bytes) -> None:
        if not secret:
            raise ValueError("store: empty encryption secret")
        self._inner = inner
        self._aead = _aead_from_secret(secret)

    def _seal(self, plain: str) -> str:
        if not plain or plain.startswith(ENC_PREFIX):
            return plain
        nonce = secrets.token_bytes(GCM_NONCE_SIZE)
        ct = self._aead.encrypt(nonce, plain.encode("utf-8"), None)
        import base64
        return ENC_PREFIX + base64.b64encode(nonce + ct).decode("ascii").rstrip("=")

    def _open(self, stored: str) -> str:
        if not stored.startswith(ENC_PREFIX):
            return stored  # legacy plaintext; EncryptExisting will upgrade it
        import base64
        b64 = stored[len(ENC_PREFIX):].rstrip("=")  # written without padding; older versions padded it
        raw = base64.b64decode(b64 + "=" * (-len(b64) % 4))
        n = GCM_NONCE_SIZE
        if len(raw) < n:
            raise ValueError("store: corrupt encrypted provider key")
        try:
            pt = self._aead.decrypt(raw[:n], raw[n:], None)
        except Exception as e:
            raise ValueError(
                "store: cannot decrypt provider key — wrong AIROUTER_SECRET / key file for this database?"
            ) from e
        return pt.decode("utf-8")

    # transparent encryption on save / list --------------------------------
    def save_provider(self, p: ProviderConfig) -> None:
        cp = _copy_provider(p)
        cp.api_key = self._seal(cp.api_key)
        self._inner.save_provider(cp)
        p.id = cp.id

    def list_providers(self) -> list[ProviderConfig]:
        ps = self._inner.list_providers()
        for p in ps:
            p.api_key = self._open(p.api_key)
        return ps

    # passthrough ----------------------------------------------------------
    def create_tenant(self, t: Tenant, key_hash: str) -> None:
        return self._inner.create_tenant(t, key_hash)

    def update_tenant_profile(self, id: str, name: str, tz: str) -> None:
        return self._inner.update_tenant_profile(id, name, tz)

    def update_tenant_key_hash(self, id: str, key_hash: str) -> None:
        return self._inner.update_tenant_key_hash(id, key_hash)

    def tenant_by_id(self, id: str) -> Optional[Tenant]:
        return self._inner.tenant_by_id(id)

    def tenant_by_key_hash(self, hash: str) -> Optional[Tenant]:
        return self._inner.tenant_by_key_hash(hash)

    def list_tenants(self) -> list[Tenant]:
        return self._inner.list_tenants()

    def delete_provider(self, id: int) -> None:
        return self._inner.delete_provider(id)

    def set_pause(self, provider_id: int, until: float, reason: str) -> None:
        return self._inner.set_pause(provider_id, until, reason)

    def get_pause(self, provider_id: int) -> tuple[float, str]:
        return self._inner.get_pause(provider_id)

    def add_usage(self, tenant_id: str, provider_id: int, day: str,
                  requests: int, tokens: int, errs: int) -> None:
        return self._inner.add_usage(tenant_id, provider_id, day, requests, tokens, errs)

    def provider_day_usage(self, provider_id: int, day: str) -> tuple[int, int]:
        return self._inner.provider_day_usage(provider_id, day)

    def tenant_provider_usage(self, tenant_id: str, provider_id: int,
                              day: str) -> tuple[int, int, int]:
        return self._inner.tenant_provider_usage(tenant_id, provider_id, day)

    def tenant_day_usage(self, tenant_id: str, day: str) -> int:
        return self._inner.tenant_day_usage(tenant_id, day)

    def get_context_summary(self, tenant_id: str, conversation_id: str) -> Optional[ContextSummary]:
        return self._inner.get_context_summary(tenant_id, conversation_id)

    def save_context_summary(self, s: ContextSummary) -> None:
        return self._inner.save_context_summary(s)

    def delete_context_summary(self, tenant_id: str, conversation_id: str) -> None:
        return self._inner.delete_context_summary(tenant_id, conversation_id)

    def sqlite(self) -> Optional[tuple[sqlite3.Connection, "threading.RLock"]]:
        return self._inner.sqlite()

    def update_tenant_cap(self, id: str, daily_limit: int, pool_only: bool, disabled: bool) -> None:
        return self._inner.update_tenant_cap(id, daily_limit, pool_only, disabled)

    def tenant_pool_day_usage(self, tenant_id: str, day: str) -> int:
        return self._inner.tenant_pool_day_usage(tenant_id, day)

    def add_history(self, e: HistoryEntry) -> None:
        return self._inner.add_history(e)

    def list_history(self, q: HistoryQuery) -> tuple[list[HistoryEntry], str]:
        return self._inner.list_history(q)

    def get_history(self, tenant_id: str, id: str) -> Optional[HistoryEntry]:
        return self._inner.get_history(tenant_id, id)

    def delete_history(self, tenant_id: str, d: HistoryDelete) -> int:
        return self._inner.delete_history(tenant_id, d)

    def purge_history_before(self, ns: int) -> int:
        return self._inner.purge_history_before(ns)

    def list_conversations(self, tenant_id: str, limit: int = 0) -> list[ConversationSummary]:
        return self._inner.list_conversations(tenant_id, limit)

    def set_tenant_history(self, tenant_id: str, off: bool) -> None:
        return self._inner.set_tenant_history(tenant_id, off)

    def set_provider_caps(self, id: int, caps: list[str], source: str) -> None:
        return self._inner.set_provider_caps(id, caps, source)

    def save_voice(self, v: VoiceRecord) -> None:
        return self._inner.save_voice(v)

    def voice_by_id(self, voice_id: str) -> Optional[VoiceRecord]:
        return self._inner.voice_by_id(voice_id)

    def list_voices(self, tenant_id: str = "") -> list[VoiceRecord]:
        return self._inner.list_voices(tenant_id)

    def delete_voice(self, voice_id: str) -> None:
        return self._inner.delete_voice(voice_id)

    def set_voice_shared(self, voice_id: str, shared: bool) -> None:
        return self._inner.set_voice_shared(voice_id, shared)

    def close(self) -> None:
        return self._inner.close()

    # re-encrypt legacy plaintext keys -------------------------------------
    def encrypt_existing(self) -> int:
        """Re-save any provider whose key is still plaintext.

        Safe to call on every start. Returns how many rows it upgraded.
        """
        # Bypass our own decryption by reading from the inner store directly.
        ps = self._inner.list_providers()
        n = 0
        for p in ps:
            if not p.api_key or p.api_key.startswith(ENC_PREFIX):
                continue
            p.api_key = self._seal(p.api_key)
            self._inner.save_provider(p)
            n += 1
        return n


def master_secret(key_file: str) -> tuple[bytes, str]:
    """Find the encryption secret.

    Order:

    1. ``$AIROUTER_SECRET`` if set.
    2. The contents of ``key_file`` if it exists (mode ``0600``).
    3. A new random 32-byte hex string written to ``key_file`` with mode
       ``0600``.

    ``source`` describes where it came from (safe to log). Never log the
    secret itself.
    """
    v = os.environ.get("AIROUTER_SECRET", "").strip()
    if v:
        return v.encode("utf-8"), "$AIROUTER_SECRET"
    try:
        with open(key_file, "r", encoding="utf-8") as f:
            s = f.read().strip()
        if s:
            return s.encode("utf-8"), key_file
    except FileNotFoundError:
        pass  # first start: a key is created below
    raw = secrets.token_bytes(32)
    s = raw.hex()
    # Create with restrictive perms (best-effort on Windows)
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (s + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return s.encode("utf-8"), key_file + " (new)"


def open_sqlite_store(path: str, logf=None) -> tuple[EncryptedStore, str]:
    """Open the SQLite database at ``path`` as an :class:`EncryptedStore`.

    The secret is ``$AIROUTER_SECRET`` or ``<path>.key`` (mode 0600, created
    on first use). Keys written by older versions in plaintext are encrypted
    on first open.
    """
    base = SQLStore(path)
    secret, source = master_secret(path + ".key")
    enc = EncryptedStore(base, secret)
    n = enc.encrypt_existing()
    if n > 0 and logf is not None:
        logf("encrypted %d provider key(s) that were stored in plaintext", n)
    return enc, source


__all__ = [
    "Store",
    "MemoryStore",
    "SQLStore",
    "EncryptedStore",
    "SCHEMA",
    "new_api_key",
    "hash_key",
    "master_secret",
    "open_sqlite_store",
]
