"""One call for a dashboard: a tenant's cap, usage and live provider state.

Python port of ``pkg/router/overview.go``.
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .limiter import loc_for
from .types import DEFAULT_TENANT_ID, ErrUnknownTenant, Tenant, _iso

if TYPE_CHECKING:  # pragma: no cover
    from .router import Router


@dataclass
class CapStatus:
    limit: int = 0               # 0 = unlimited
    used: int = 0                # today toward the cap. Normal cap: every attempt, failed too. Pool-only: only successful shared-pool requests
    remaining: int = -1          # -1 when unlimited
    pool_only: bool = False      # own-key requests are free and never counted
    reached: bool = False        # true when the cap is used up
    resets_in_seconds: int = 0   # until the tenant's next midnight
    own_requests_today: int = 0  # answered by the tenant's own keys (free under a pool-only cap)
    pool_requests_today: int = 0  # answered by the shared pool

    def to_dict(self) -> dict[str, Any]:
        return {"limit": self.limit, "used": self.used, "remaining": self.remaining, "pool_only": self.pool_only,
                "reached": self.reached, "resets_in_seconds": self.resets_in_seconds,
                "own_requests_today": self.own_requests_today, "pool_requests_today": self.pool_requests_today}


@dataclass
class TenantOverview:
    tenant: Tenant
    cap: CapStatus
    usage: Any                       # UsageReport
    own: list = field(default_factory=list)      # the tenant's own models (full live status)
    shared: list = field(default_factory=list)   # shared-pool models: name, state, reset; keys and other tenants' numbers are never shown
    server_time: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"tenant": self.tenant.to_dict(), "cap": self.cap.to_dict(), "usage": self.usage.to_dict(),
                "own": [s.to_dict() for s in self.own], "shared": self.shared, "server_time": _iso(self.server_time)}


def tenant_overview(r: "Router", tenant_id: str = "") -> TenantOverview:
    """Everything a dashboard needs for one tenant in one call."""
    tenant_id = tenant_id or DEFAULT_TENANT_ID
    t = r.store.tenant_by_id(tenant_id)
    if t is None:
        raise ErrUnknownTenant()
    now = r.now()
    usage = r.usage(tenant_id, "")
    statuses = r.status(tenant_id)
    own = [s for s in statuses if s.tenant_id and s.tenant_id == tenant_id]
    reset = {s.name: s.resets_in_seconds for s in statuses if not s.tenant_id}
    shared = [{"name": s.name, "model": s.model, "category": s.category, "state": s.state,
               "resets_in_seconds": reset.get(s.name, 0)} for s in statuses if not s.tenant_id]

    loc = loc_for(t.tz)
    local = _dt.datetime.fromtimestamp(now, loc)
    day = local.strftime("%Y-%m-%d")
    total = r.store.tenant_day_usage(tenant_id, day)
    pool = r.store.tenant_pool_day_usage(tenant_id, day)
    own_names = {s.name for s in own}
    own_served = sum(max(0, u.tenant_requests - u.tenant_errors) for u in usage.providers if u.provider in own_names)

    c = CapStatus(limit=t.daily_request_limit, pool_only=t.pool_only_cap, remaining=-1,
                  pool_requests_today=pool, own_requests_today=own_served)
    c.used = pool if t.pool_only_cap else total  # a normal cap counts every attempt, failed ones included
    if t.daily_request_limit > 0:
        c.remaining = max(0, t.daily_request_limit - c.used)
        c.reached = c.used >= t.daily_request_limit
    nxt = local.replace(hour=0, minute=0, second=0, microsecond=0) + _dt.timedelta(days=1)
    c.resets_in_seconds = int((nxt - local).total_seconds())
    return TenantOverview(tenant=t, cap=c, usage=usage, own=own, shared=shared, server_time=now)


def update_tenant_cap(r: "Router", id: str, daily_limit: int, pool_only: bool, disabled: bool) -> Tenant:
    """Change a tenant's daily request cap, what it counts, or disable it."""
    if daily_limit < 0:
        raise ValueError("daily limit cannot be negative")
    try:
        r.store.update_tenant_cap(id, daily_limit, pool_only, disabled)
    except Exception as e:
        from .types import ErrNotFound
        if isinstance(e, ErrNotFound):
            raise ErrUnknownTenant() from e
        raise
    t = r.store.tenant_by_id(id)
    assert t is not None
    return t
