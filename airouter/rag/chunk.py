"""Cutting text into chunks of about the same size, without cutting sentences in half."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .base import MAX_CHUNK_TOKENS, MIN_CHUNK_TOKENS


@dataclass
class Section:
    """A piece of a document with a known place. Chunks never cross a section, so every chunk can cite where it
    came from."""

    text: str
    page: int = 0      # 1-based; 0 when the format has no pages
    heading: str = ""  # "Chapter > Part" path of the headings above it


@dataclass
class Piece:
    text: str
    page: int
    section: str
    tokens: int


def est_tokens(s: str) -> int:
    """About 4 characters per token, the same estimate the router uses."""
    return (len(s) + 3) // 4


_Unit = tuple[str, str, int]  # text, what sat before it in the source, tokens
_LEVELS = ("\n\n", "\n", ". ", " ")
_SENTENCE_RE = re.compile(r"(?<=[.!?。؟])(?=\s|$)")


def split(sections: list[Section], target: int) -> list[Piece]:
    """Cut sections into chunks of about ``target`` tokens with about 12% overlap: paragraphs first, then lines,
    then sentences, then words, so a sentence is only cut when it is longer than a whole chunk."""
    target = min(max(target, MIN_CHUNK_TOKENS), MAX_CHUNK_TOKENS)
    out: list[Piece] = []
    for sec in sections:
        for text in _pack(_units(sec.text, target, "\n\n", 0), target, target * 12 // 100):
            out.append(Piece(text, sec.page, sec.heading, est_tokens(text)))
    return out


def _units(text: str, mx: int, sep: str, level: int) -> list[_Unit]:
    text = text.strip()
    if not text:
        return []
    n = est_tokens(text)
    if n <= mx:
        return [(text, sep, n)]
    if level >= len(_LEVELS):  # one "word" longer than a chunk (a base64 blob, a long URL): cut it hard
        return [(text[i:i + mx * 4], " ", est_tokens(text[i:i + mx * 4])) for i in range(0, len(text), mx * 4)]
    lv = _LEVELS[level]
    parts = _SENTENCE_RE.split(text) if lv == ". " else text.split(lv)
    parts = [p for p in parts if p.strip()]
    if len(parts) <= 1:
        return _units(text, mx, sep, level + 1)
    joiner = " " if lv == ". " else lv
    out: list[_Unit] = []
    for i, p in enumerate(parts):
        out += _units(p, mx, joiner if i else sep, level + 1)
    return out


def _pack(units: list[_Unit], target: int, overlap: int) -> list[str]:
    """Join units into chunks of at most ``target`` tokens, repeating the last units of a chunk (up to
    ``overlap`` tokens) at the start of the next one."""
    out: list[str] = []
    cur: list[_Unit] = []
    size = fresh = 0  # fresh: units in cur that are not overlap
    for u in units:
        if size + u[2] > target and fresh:
            out.append(_render(cur))
            tail: list[_Unit] = []
            t = 0
            for v in reversed(cur[1:]):  # never repeat the whole chunk
                if t + v[2] > overlap:
                    break
                tail.insert(0, v)
                t += v[2]
            cur, size, fresh = tail, t, 0
        cur.append(u)
        size += u[2]
        fresh += 1
    if fresh:
        out.append(_render(cur))
    return out


def _render(units: list[_Unit]) -> str:
    return "".join((u[1] if i else "") + u[0] for i, u in enumerate(units))
