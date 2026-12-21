"""The in-memory search index of a knowledge base (vectors and BM25 keywords) and the cache that holds indexes."""
from __future__ import annotations

import math
import re
import sys
import threading
import unicodedata
from array import array
from collections import Counter, OrderedDict
from typing import Callable, Optional

from .base import KB, Chunk, Hit, matches

try:
    import numpy as _np
except ImportError:  # works without it, only slower
    _np = None  # type: ignore[assignment]

DEFAULT_CACHE_ENTRIES = 12          # how many indexes may be held at once
DEFAULT_CACHE_BYTES = 768 << 20     # the (estimated) memory they may use together

Scored = tuple[int, float]  # position of the chunk, score


# ----- vectors ------------------------------------------------------------------


def encode_vec(v: list[float]) -> bytes:
    """Little-endian float32, the format vectors are stored in."""
    a = array("f", v)
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def decode_vec(b: bytes) -> array:
    a = array("f")
    a.frombytes(b[:len(b) // 4 * 4])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else list(v)


# ----- words --------------------------------------------------------------------

_ASCII_RUN_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_SEP_RE = re.compile(r"[._-]+")
_SPACELESS_RE = re.compile(  # scripts written without spaces between words
    "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff"        # Thai, Lao, Burmese, Khmer
    "\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9d"         # Japanese kana
    "\u2e80-\u2fdf\u3005\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")  # Han


def _add_run(run: str, out: list[str]) -> None:
    out.extend(p for p in _SEP_RE.split(run) if len(p) > 1 or p.isdecimal())
    whole = run.strip("-_.")
    if len(whole) >= 3 and _SEP_RE.search(whole):
        out.append(whole)


def tokenize(s: str) -> list[str]:
    """Lowercase and split on anything that is not a letter or digit. Words joined by - _ or . (error codes, file
    names, versions: ERR-4021, v1.2.3) are also kept whole, so an exact identifier still matches exactly.

    Two things keep non-Latin text searchable: combining marks (Hindi vowel signs, accents written as separate
    characters) stay inside their word, and Arabic-script short-vowel marks are dropped so that a vocalized and an
    unvocalized spelling match. Languages written without spaces (Chinese, Japanese kana, Thai, Lao, Khmer,
    Burmese) are indexed as overlapping two-character pieces.
    """
    out: list[str] = []
    s = s.lower()
    if s.isascii():
        for m in _ASCII_RUN_RE.finditer(s):
            _add_run(m.group(), out)
        return out
    run: list[str] = []
    dense: list[str] = []

    def flush_run() -> None:
        if run:
            _add_run("".join(run), out)
            run.clear()

    def flush_dense() -> None:
        if len(dense) == 1:
            out.append(dense[0])
        else:
            out.extend(dense[i] + dense[i + 1] for i in range(len(dense) - 1))
        dense.clear()

    for c in s:
        if "\u064b" <= c <= "\u065f" or c in "\u0670\u0640":  # short-vowel marks, tatweel
            continue
        if c > "\u0dff" and _SPACELESS_RE.match(c):
            flush_run()
            dense.append(c)
            continue
        if dense:
            flush_dense()
        if c.isalnum() and unicodedata.category(c)[0] == "L" or c.isdecimal():
            run.append(c)
        elif run and (c in "-_." or unicodedata.category(c)[0] == "M"):
            run.append(c)
        else:
            flush_run()
    flush_run()
    if dense:
        flush_dense()
    return out


# ----- index --------------------------------------------------------------------


class Index:
    """Normalized vectors for cosine search and an inverted index for BM25 keyword search. Read-only once built."""

    def __init__(self, kb: KB, chunks: list[Chunk], rev: int) -> None:
        self.rev, self.kb, self.chunks = rev, kb, chunks
        self.by_id = {c.id: i for i, c in enumerate(chunks)}
        self.post: dict[str, list[tuple[int, int]]] = {}
        self.dl: list[int] = []
        for i, c in enumerate(chunks):
            words = Counter(tokenize(f"{c.section} {c.doc_name} {c.text}"))
            self.dl.append(sum(words.values()))
            for t, f in words.items():
                self.post.setdefault(sys.intern(t), []).append((i, f))
        self.avgdl = (sum(self.dl) / len(chunks) if chunks else 0.0) or 1.0
        size = kb.dims * 4
        self._rows = [i for i, c in enumerate(chunks) if size and len(c.vec) == size]
        self._mat = None
        self._vecs: list[array] = []
        if _np is not None:
            if self._rows:
                m = _np.frombuffer(b"".join(chunks[i].vec for i in self._rows), dtype="<f4").reshape(-1, kb.dims)
                n = _np.linalg.norm(m, axis=1, keepdims=True)
                self._mat = m / _np.where(n == 0, 1, n)
        else:
            self._vecs = [array("f", normalize(decode_vec(chunks[i].vec))) for i in self._rows]  # type: ignore[arg-type]
        text = 0
        for c in chunks:
            c.vec = b""  # held in the matrix from here on
            text += len(c.text) + len(c.section) + 400
        self.size = len(self._rows) * size + text + sum(80 * len(p) + 100 for p in self.post.values())

    def mask(self, flt: dict[str, str]) -> Optional[list[bool]]:
        """The chunks whose document has every key=value of the filter; None when there is no filter."""
        return [matches(c.meta, flt) for c in self.chunks] if flt else None

    def vector_top(self, q: list[float], n: int, mask: Optional[list[bool]]) -> list[Scored]:
        """The n chunks closest to q (cosine similarity; q must be normalized)."""
        if not self._rows or len(q) != self.kb.dims:
            return []
        if self._mat is not None:
            sims = (self._mat @ _np.asarray(q, dtype="<f4")).tolist()
        else:
            sims = [sum(map(float.__mul__, q, v)) for v in self._vecs]
        return _top([(i, s) for i, s in zip(self._rows, sims) if mask is None or mask[i]], n)

    def keyword_top(self, query: str, n: int, mask: Optional[list[bool]]) -> list[Scored]:
        """The n best BM25 matches for the query words."""
        k1, b = 1.2, 0.75
        total = len(self.chunks)
        score: dict[int, float] = {}
        for t in dict.fromkeys(tokenize(query)):
            ps = self.post.get(t)
            if not ps:
                continue
            idf = math.log(1 + (total - len(ps) + 0.5) / (len(ps) + 0.5))
            for i, tf in ps:
                if mask is not None and not mask[i]:
                    continue
                norm = 1 - b + b * self.dl[i] / self.avgdl
                score[i] = score.get(i, 0.0) + idf * tf * (k1 + 1) / (tf + k1 * norm)
        return _top(list(score.items()), n)

    def fuse(self, vec: list[Scored], kw: list[Scored], k: int) -> list[Hit]:
        """Merge the two ranked lists with reciprocal rank fusion: a chunk near the top of either list ranks high, and
        one near the top of both ranks highest. It needs no tuning and does not depend on the two score scales."""
        hits: dict[int, Hit] = {}
        for attr, ranked in (("cosine", vec), ("keyword", kw)):
            for r, (i, s) in enumerate(ranked, 1):
                h = hits.setdefault(i, Hit(self.chunks[i]))
                h.score += 1 / (60 + r)
                setattr(h, attr, s)
        return sorted(hits.values(), key=lambda h: (-h.score, h.chunk.id))[:k]


def _top(s: list[Scored], n: int) -> list[Scored]:
    if len(s) > 4 * n:
        import heapq
        return heapq.nsmallest(n, s, key=lambda x: (-x[1], x[0]))
    return sorted(s, key=lambda x: (-x[1], x[0]))[:n]


# ----- cache --------------------------------------------------------------------


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.ix: Optional[Index] = None


class IndexCache:
    """Keeps recently used indexes, dropping the least recently used when there are too many of them or when together
    they take too much memory. At most one build of an index runs at a time: concurrent searches of a cold
    knowledge base wait for the first one instead of each loading every vector from the database."""

    def __init__(self, entries: int = DEFAULT_CACHE_ENTRIES, size: int = DEFAULT_CACHE_BYTES) -> None:
        self.max_entries, self.max_bytes = entries, size
        self.bytes = 0
        self._mu = threading.Lock()
        self._m: OrderedDict[tuple[str, str], Index] = OrderedDict()  # last = most recently used
        self._flight: dict[tuple[str, str], _Flight] = {}

    def __len__(self) -> int:
        return len(self._m)

    def __contains__(self, key: tuple[str, str]) -> bool:
        return key in self._m

    def set_limits(self, entries: int, size: int) -> None:
        """0 or less keeps the current setting."""
        with self._mu:
            self.max_entries = entries if entries > 0 else self.max_entries
            self.max_bytes = size if size > 0 else self.max_bytes
            self._evict()

    def get(self, key: tuple[str, str], rev: int, build: Callable[[], Index]) -> Index:
        """The current index of ``key`` (same revision), built with ``build`` when it is not cached."""
        while True:
            with self._mu:
                ix = self._m.get(key)
                if ix is not None and ix.rev == rev:
                    self._m.move_to_end(key)
                    return ix
                flight = self._flight.get(key)
                if flight is None:
                    mine = self._flight[key] = _Flight()
                    break
            flight.done.wait()
            if flight.ix is not None and flight.ix.rev >= rev:
                return flight.ix
            # the shared build is older than what is needed, or failed: build our own
        try:
            mine.ix = build()
            return mine.ix
        finally:
            with self._mu:
                self._flight.pop(key, None)
                if mine.ix is not None:
                    self._put(key, mine.ix)
            mine.done.set()

    def _put(self, key: tuple[str, str], ix: Index) -> None:
        old = self._m.pop(key, None)
        self.bytes += ix.size - (old.size if old else 0)
        self._m[key] = ix
        self._evict()

    def _evict(self) -> None:
        # The most recent index is never dropped, so a search always has its index.
        while len(self._m) > 1 and (len(self._m) > self.max_entries or self.bytes > self.max_bytes):
            _, ix = self._m.popitem(last=False)
            self.bytes -= ix.size

    def drop(self, key: tuple[str, str]) -> None:
        with self._mu:
            ix = self._m.pop(key, None)
            if ix:
                self.bytes -= ix.size
