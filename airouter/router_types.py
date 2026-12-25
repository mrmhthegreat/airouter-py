"""Small pieces shared by the router and the modules it calls (speech, embeddings, tenant providers ...).

They live here so those modules do not have to import :mod:`airouter.router`, which imports them.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .limiter import KIND_BAD_REQUEST, ProviderState
from .types import AirouterError, AllFailedError, Attempt, BadRequestError, ProviderConfig

MAX_HISTORY_TURNS = 50  # most earlier turns one request can ask for


@dataclass
class Candidate:
    cfg: ProviderConfig
    state: ProviderState

    def fraction_used(self) -> float:
        with self.state.mu:
            if self.cfg.rpd > 0:
                return self.state.requests_today / float(self.cfg.rpd)
            return self.state.requests_today / 1000.0


@dataclass
class TenantLimits:
    rpm: Optional[int] = None
    rpd: Optional[int] = None
    tpm: Optional[int] = None
    workers: Optional[int] = None
    priority: Optional[int] = None


def only_own(cands: list[Candidate]) -> list[Candidate]:
    """Keep only the tenant's own providers."""
    return [c for c in cands if c.cfg.tenant_id]


def all_failed(attempts: list[Attempt]) -> AirouterError:
    """Build the right error once every candidate has failed.

    If every attempt was rejected as a bad request, that is the caller's
    fault (HTTP 400), not a provider outage (HTTP 502).
    """
    if attempts and all(a.kind == KIND_BAD_REQUEST for a in attempts):
        return BadRequestError(attempts[0].error, attempts)
    return AllFailedError(attempts)
