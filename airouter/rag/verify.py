"""Checking an answer against its sources with code, not with a model."""
from __future__ import annotations

import re

from .base import Verification

CITE_RE = re.compile(r"\[(\d{1,3})\]")
DEFAULT_FALLBACK = "I could not find a verified answer to this in the documents."
_NUMBER_RE = re.compile(r"\d+(?:[.,:]\d+)*")


def verify_answer(answer: str, sources: list[str]) -> Verification:
    """Check an answer that cites its sources as [1], [2]...:

    * it must cite at least one source;
    * every cited number must be one of the sources it was given (1..len(sources));
    * every number in the answer (a price, a quantity, a date) must also appear in the cited sources.

    ``sources[i]`` is the text of source [i+1]. This does not prove the answer is true; it stops invented
    figures and uncited claims.
    """
    cited = sorted({int(n) for n in CITE_RE.findall(answer)})
    if not cited:
        return Verification(reason="no citation")
    for n in cited:
        if n < 1 or n > len(sources):
            return Verification(reason=f"cites a source that was not given: [{n}]")
    bad = unsupported_numbers(CITE_RE.sub("", answer), "\n".join(sources[n - 1] for n in cited))
    if bad:
        return Verification(reason="number not in the cited sources", unsupported_numbers=bad)
    return Verification(passed=True)


def _norm(s: str) -> str:
    """Drop thousands separators (a comma or dot followed by exactly three digits), so 1,500 equals 1500."""
    for sep in ",.":
        head, *rest = s.split(sep)
        if rest and all(len(p) == 3 for p in rest):
            s = head + "".join(rest)
    return s


def unsupported_numbers(answer: str, source: str) -> list[str]:
    """The numbers in ``answer`` that do not appear in ``source``. Numbers are whole tokens: 15 is not found
    inside 150, and 1,500 equals 1500."""
    have: set[str] = set()
    for n in _NUMBER_RE.findall(source):
        have |= {n, _norm(n)}
    bad: dict[str, str] = {}
    for n in _NUMBER_RE.findall(answer):
        if n not in have and _norm(n) not in have:
            bad.setdefault(_norm(n), n)
    return list(bad.values())


def numbers_grounded(answer: str, source: str) -> bool:
    return not unsupported_numbers(answer, source)
