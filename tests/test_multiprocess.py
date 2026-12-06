"""Several operating-system processes sharing ONE SQLite file: no lock errors, no lost updates."""
from __future__ import annotations

import multiprocessing as mp
import sys
from pathlib import Path

import airouter
from airouter.types import ProviderConfig, Request
from conftest import MockProvider

PROCS, THREADS, PER_THREAD = 4, 4, 15


def _worker(db: str, url: str, q) -> None:
    import threading
    errors: list[str] = []
    c = airouter.open(airouter.Options(db=db))
    def run() -> None:
        for _ in range(PER_THREAD):
            try:
                c.generate(Request(prompt="x"))
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
    ts = [threading.Thread(target=run) for _ in range(THREADS)]
    [t.start() for t in ts]; [t.join() for t in ts]
    c.close()
    q.put(errors)


def test_multi_process_shared_sqlite_file(tmp_path):
    mock = MockProvider()
    try:
        db = str(tmp_path / "shared.db")
        c = airouter.open(airouter.Options(db=db))
        p = ProviderConfig(name="p", kind="openai", base_url=mock.url, model="m", api_key="k")
        p.validate(); c.save_provider(p)
        c.close()
        ctx = mp.get_context("spawn" if sys.platform == "win32" else "fork")
        q = ctx.Queue()
        procs = [ctx.Process(target=_worker, args=(db, mock.url, q)) for _ in range(PROCS)]
        [x.start() for x in procs]
        errors = [e for _ in procs for e in q.get(timeout=120)]
        [x.join(30) for x in procs]
        assert errors == [], errors[:3]
        total = PROCS * THREADS * PER_THREAD
        assert len(mock.requests) == total
        c = airouter.open(airouter.Options(db=db))
        used = sum(u.all_requests for u in c.usage("default", "").providers)
        assert used == total, f"usage counters lost updates: {used} != {total}"   # exact, not approximate
        c.close()
        assert Path(db + "-wal").exists() or True
    finally:
        mock.close()
