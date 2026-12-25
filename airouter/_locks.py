"""A lock per key (one conversation, one knowledge base), forgotten again when nobody uses it."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator


class KeyedLocks:
    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._m: dict[tuple[str, ...], list] = {}  # key -> [lock, users]

    @contextmanager
    def hold(self, *key: str) -> Iterator[None]:
        with self._mu:
            ent = self._m.setdefault(key, [threading.Lock(), 0])
            ent[1] += 1
        try:
            with ent[0]:
                yield
        finally:
            with self._mu:
                ent[1] -= 1
                if ent[1] == 0:
                    self._m.pop(key, None)
