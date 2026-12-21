"""The cooldown rules: how each kind of upstream failure is penalised, and when quotas reset."""
from __future__ import annotations

import datetime as dt

import pytest
import requests

from airouter import limiter as L
from airouter.router import Options, new
from airouter.store import MemoryStore
from airouter.types import HTTPError, ProviderConfig

NOW = 1_800_000_000.0   # an arbitrary fixed "now"


def cfg(**kw) -> ProviderConfig:
    p = ProviderConfig(name="p", kind="openai", base_url="http://x", model="m", api_key="k", **kw)
    p.validate()
    return p


def fail(err, p=None, state=None, now=NOW):
    p, state = p or cfg(), state or L.ProviderState()
    kind, status = L.classify_failure(err=err, cfg=p, state=state, now=now)
    return kind, status, state


@pytest.mark.parametrize("code", [401, 403, 404])
def test_bad_key_or_model_pauses_for_24_hours(code):
    kind, status, st = fail(HTTPError(code=code, body="invalid api key"))
    assert (kind, status) == (L.KIND_AUTH, code) and st.dead_until == NOW + 24 * 3600


def test_402_billing_pauses_for_one_hour():
    kind, _, st = fail(HTTPError(code=402, body="insufficient credits"))
    assert kind == L.KIND_BILLING and st.dead_until == NOW + 3600


def test_429_short_cooldown_uses_retry_after_hint():
    kind, status, st = fail(HTTPError(code=429, body="slow down", retry_after=12))
    assert (kind, status) == (L.KIND_RATE_LIMIT, 429) and st.cool_until == pytest.approx(NOW + 12, abs=1.5) and st.dead_until == 0


def test_429_without_hint_uses_default_window():
    _, _, st = fail(HTTPError(code=429, body="slow down"))
    assert st.cool_until == pytest.approx(NOW + L.DEFAULT_RATE_WINDOW, abs=1.5)


def test_429_with_a_long_hint_is_a_daily_limit_until_local_midnight():
    p = cfg(reset_tz="America/Los_Angeles")
    kind, _, st = fail(HTTPError(code=429, body="quota", retry_after=3 * 3600), p=p)
    assert kind == L.KIND_DAILY_LIMIT and st.dead_until == pytest.approx(NOW + L.until_reset(p, NOW), abs=2)


@pytest.mark.parametrize("body", ["You exceeded your current quota (per day)", "RESOURCE_EXHAUSTED: requests per day exceeded"])
def test_429_that_says_daily_in_the_body_is_a_daily_limit(body):
    kind, _, st = fail(HTTPError(code=429, body=body))
    assert kind == L.KIND_DAILY_LIMIT and st.dead_until > NOW + 600


@pytest.mark.parametrize("code", [400, 413, 422])
def test_request_errors_are_the_callers_fault_no_penalty(code):
    kind, _, st = fail(HTTPError(code=code, body="messages must not be empty"))
    assert kind == L.KIND_BAD_REQUEST and st.dead_until == 0 and st.cool_until == 0


def test_three_config_looking_400s_in_a_row_pause_the_provider_for_a_day():
    p, st = cfg(), L.ProviderState()
    for _ in range(3):
        fail(HTTPError(code=400, body="The model `m` does not exist"), p=p, state=st)
    assert st.dead_until == NOW + 24 * 3600


def test_server_errors_back_off_exponentially_and_success_resets():
    p, st = cfg(), L.ProviderState()
    waits = []
    for _ in range(4):
        fail(HTTPError(code=503, body="overloaded"), p=p, state=st)
        waits.append(round(st.cool_until - NOW))
    assert waits == [20, 40, 80, 160]
    st.mark_success()
    fail(HTTPError(code=503, body="overloaded"), p=p, state=st)
    assert round(st.cool_until - NOW) == 20


def test_backoff_is_capped():
    p, st = cfg(), L.ProviderState()
    for _ in range(12):
        fail(HTTPError(code=500, body="x"), p=p, state=st)
    assert st.cool_until - NOW == L.MAX_BACKOFF


@pytest.mark.parametrize("err,kind", [
    (requests.ConnectTimeout("timed out"), L.KIND_TIMEOUT),
    (requests.ConnectionError("Connection refused"), L.KIND_TRANSIENT),
    (L.BadResponseError("empty text"), L.KIND_BAD_RESPONSE),
])
def test_network_problems_and_bad_responses(err, kind):
    got, status, st = fail(err)
    assert got == kind and status == 0
    if kind == L.KIND_BAD_RESPONSE:
        assert st.cool_until == 0 and st.dead_until == 0     # the provider is healthy: no penalty
    else:
        assert st.cool_until > NOW                           # backs off


def test_penalties_are_per_provider_state_not_global():
    a, b = L.ProviderState(), L.ProviderState()
    fail(HTTPError(code=401, body="bad key"), state=a)
    assert a.dead_until > NOW and b.dead_until == 0


# ---- daily reset in the provider's own timezone ------------------------------

def test_day_rolls_over_at_the_providers_local_midnight():
    la = cfg(reset_tz="America/Los_Angeles")
    utc = cfg(reset_tz="UTC")
    t = dt.datetime(2026, 12, 6, 7, 30, tzinfo=dt.timezone.utc).timestamp()    # 23:30 on Dec 5 in Los Angeles
    assert L.day_of(la, t) == "2026-12-05" and L.day_of(utc, t) == "2026-12-06"
    t2 = t + 3600                                                              # 00:30 Dec 6 in Los Angeles
    assert L.day_of(la, t2) == "2026-12-06"


def test_until_reset_counts_to_just_after_local_midnight():
    la = cfg(reset_tz="America/Los_Angeles")
    t = dt.datetime(2026, 12, 6, 7, 30, tzinfo=dt.timezone.utc).timestamp()    # 23:30 local
    assert L.until_reset(la, t) == pytest.approx(31 * 60, abs=1)               # 00:01 is 31 minutes away


def test_unknown_timezone_falls_back_to_utc():
    assert L.loc_for("Mars/Olympus") is not None
    p = cfg()
    p.reset_tz = "Mars/Olympus"
    assert L.day_of(p, NOW) == dt.datetime.fromtimestamp(NOW, dt.timezone.utc).strftime("%Y-%m-%d")


# ---- acquire(): per-minute and per-day limits ------------------------------------

def test_requests_per_minute_limit_keeps_a_ten_percent_safety_margin_then_frees_after_a_minute():
    r = new(Options(store=MemoryStore()))
    p, st = cfg(rpm=10, workers=20), L.ProviderState()
    for i in range(9):                                   # 90% of 10: never ride the provider's real limit
        ok, *_ = r._acquire(p, st, NOW + i)
        assert ok, i
        st.release(NOW + i, 10)
    ok, wait, daily, why = r._acquire(p, st, NOW + 10)
    assert not ok and not daily and "per-minute" in why and 49 <= wait <= 51   # first hit leaves the window at NOW+60
    ok, *_ = r._acquire(p, st, NOW + 61)
    assert ok


def test_worker_slots_limit_parallel_requests():
    r = new(Options(store=MemoryStore()))
    p, st = cfg(workers=1), L.ProviderState()
    assert r._acquire(p, st, NOW)[0]
    ok, wait, _, why = r._acquire(p, st, NOW)            # the first request is still running
    assert not ok and why == "busy" and wait == 0.25
    st.release(NOW, 5)
    assert r._acquire(p, st, NOW)[0]


def test_daily_request_limit_blocks_until_reset():
    r = new(Options(store=MemoryStore()))
    p, st = cfg(rpd=1, reset_tz="UTC"), L.ProviderState()
    ok, *_ = r._acquire(p, st, NOW); assert ok
    st.release(NOW, 5)
    ok, wait, daily, why = r._acquire(p, st, NOW + 5)
    assert not ok and daily is True and wait == pytest.approx(L.until_reset(p, NOW + 5), abs=5)
    ok, *_ = r._acquire(p, st, NOW + 86400 + 120)   # the next day
    assert ok
