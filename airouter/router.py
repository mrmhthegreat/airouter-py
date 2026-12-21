"""The core router.

The router takes a :class:`~airouter.types.Request`, picks the best available
provider, sends the prompt, fails over automatically on errors or limits,
and returns the :class:`~airouter.types.Response`. Provider selection
respects per-provider per-model RPM/RPD/TPM limits, per-provider timezone
resets, and tenant-level daily caps. Long cooldowns (daily limit, bad key)
are persisted to the store so they survive restarts.
"""
from __future__ import annotations

import dataclasses
import json as _json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import requests

from . import preset as _preset
from .limiter import (
    BadResponseError,
    DEFAULT_AUDIO_SEC_GUESS,
    DEFAULT_TOKEN_GUESS,
    KIND_BAD_REQUEST,
    ProviderState,
    RequestHit,
    classify_failure,
    day_of,
    loc_for,
    observe_rate_headers,
    until_reset,
)
from . import router_history as _hist
from . import caps as _caps_mod
from . import voices as _voices_mod
from . import overview as _overview_mod
from .attach import new_attach_set
from .router_history import HistoryOptions, HistState
from .store import Store
from .types import (
    CATEGORY_TEXT,
    DEFAULT_TENANT_ID,
    AirouterError,
    AllFailedError,
    Attempt,
    BadRequestError,
    ErrNoProviders,
    ErrTenantDisabled,
    ErrTimeout,
    ErrUnknownTenant,
    ExhaustedError,
    HTTPError,
    Message,
    ProviderConfig,
    Request,
    Response,
    Tenant,
    TenantLimitError,
)

# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


@dataclass
class Options:
    """Configure a new :class:`Router`."""

    store: Optional[Store] = None
    db: str = ""                    # SQLite file (used by airouter.open when store is None)
    strategy: str = ""              # "priority" (default) | "spread"
    max_wait: float = 20.0          # how long Generate may wait for a briefly-limited provider
    attempt_timeout: float = 60.0   # bounds ONE upstream call
    request_timeout: float = 120.0  # bounds a whole Generate call including every failover
    session: Optional[requests.Session] = None
    tenant_policy: "TenantPolicy" = None  # type: ignore[assignment]
    ollama_url: str = ""
    now: Callable[[], float] = field(default_factory=lambda: time.time)  # type: ignore[assignment]
    refresh_every: float = 5.0      # how often provider configs are re-read from the Store
    logf: Optional[Callable[..., None]] = None
    # Saves every request and its result in the database (see HistoryOptions). Off by default in the library.
    history: HistoryOptions = field(default_factory=HistoryOptions)


# ---------------------------------------------------------------------------
# Candidate
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    cfg: ProviderConfig
    state: ProviderState

    def fraction_used(self) -> float:
        with self.state.mu:
            if self.cfg.rpd > 0:
                return self.state.requests_today / float(self.cfg.rpd)
            return self.state.requests_today / 1000.0


# ---------------------------------------------------------------------------
# TenantPolicy (forward decl; full impl lives in tenantprov.py)
# ---------------------------------------------------------------------------


@dataclass
class TenantPolicy:
    """Limits what tenants may configure for themselves."""

    allow_custom_base_url: bool = False
    max_providers: int = 100
    block_ollama: bool = False
    # Lets tenants clone voices inside the SHARED ElevenLabs account. Off by default: a clone uses a
    # paid voice slot of the operator, so tenants normally clone with their own ElevenLabs key.
    # The "default" tenant (CLI / embedded use) is always allowed.
    allow_shared_voice_clone: bool = False
    max_cloned_voices: int = 10  # per tenant

# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class Router:
    """The main object. Construct once with :func:`new`, then call :meth:`generate` for each request.

    Safe for concurrent use.
    """

    def __init__(self, o: Options) -> None:
        if o.store is None:
            raise ValueError("airouter: Options.store is required")
        self.store = o.store
        self.strategy = o.strategy or "priority"
        self.max_wait = o.max_wait or 20.0
        self.attempt_timeout = o.attempt_timeout or 60.0
        self.request_timeout = o.request_timeout or 120.0
        self.session = o.session or requests.Session()
        self.now: Callable[[], float] = o.now if callable(o.now) else time.time
        self.refresh = o.refresh_every or 5.0
        self.tpolicy = o.tenant_policy or TenantPolicy()
        if self.tpolicy.max_providers == 0:
            self.tpolicy.max_providers = 100
        self.ollama_url = o.ollama_url
        if not self.ollama_url:
            self.ollama_url = os.environ.get("OLLAMA_HOST", "")
        if not self.ollama_url:
            self.ollama_url = _preset.DEFINITIONS["ollama"].base_url
        if "://" not in self.ollama_url:
            self.ollama_url = "http://" + self.ollama_url
        self.logf: Callable[..., None] = o.logf or (lambda *a, **kw: None)
        self._hist = HistState(o.history)
        self._vcache = _voices_mod.VoiceCache()
        self._caps = _caps_mod.CapState()  # learned capability refusals and discovery attempts

        self._mu = threading.RLock()
        self._cands: list[Candidate] = []
        self._states: dict[int, ProviderState] = {}
        self._refreshed = 0.0

        # Always have a default tenant for CLI / admin use.
        if self.store.tenant_by_id(DEFAULT_TENANT_ID) is None:
            self.create_tenant(Tenant(id=DEFAULT_TENANT_ID, name="Default", tz="UTC"))
        self.refresh_providers()

    # ---- store / refresh -------------------------------------------------
    def refresh_providers(self) -> None:
        """Re-read provider configs from the store. Live counters for unchanged providers are preserved."""
        ps = self.store.list_providers()
        with self._mu:
            fresh: list[Candidate] = []
            for p in ps:
                st = self._states.get(p.id)
                if st is None:
                    st = ProviderState()
                    self._states[p.id] = st
                fresh.append(Candidate(p, st))
            self._cands = fresh
            self._refreshed = self.now()

    def _snapshot(self) -> list[Candidate]:
        with self._mu:
            stale = (self.now() - self._refreshed) > self.refresh
        if stale:
            self.refresh_providers()
        with self._mu:
            return list(self._cands)

    # ---- candidate filtering --------------------------------------------
    def _candidates(self, req: Request) -> list[Candidate]:
        category = req.category or CATEGORY_TEXT
        out: list[Candidate] = []
        for c in self._snapshot():
            if c.cfg.disabled or (c.cfg.tenant_id and c.cfg.tenant_id != req.tenant_id):
                continue
            cfg_cat = c.cfg.category or CATEGORY_TEXT
            if cfg_cat != category:
                continue
            if req.provider and c.cfg.name != req.provider:
                continue
            out.append(c)
        strategy = req.strategy or self.strategy
        # Sort: tenant-owned first, then by strategy, then by priority, then by id.
        out.sort(key=lambda c: (
            0 if c.cfg.tenant_id else 1,
            c.fraction_used() if strategy == "spread" else 0.0,
            c.cfg.priority,
            c.cfg.id,
        ))
        return out

    # ---- tenant cap gate -------------------------------------------------
    def _cap_gate(self, tenant: Tenant, start: float) -> tuple[bool, Optional[TenantLimitError]]:
        """Apply a tenant's daily request cap. generate, speak and transcribe all call it.

        * Normal cap: when used up, raises :class:`TenantLimitError`.
        * Pool-only cap (``Tenant.pool_only_cap``): only shared-pool answers count. When used
          up it returns ``(True, err)``; the caller keeps going but may only use the tenant's
          own providers (see :func:`only_own`).
        """
        if tenant.daily_request_limit <= 0:
            return False, None
        import datetime as _dt
        loc = loc_for(tenant.tz)
        now = _dt.datetime.fromtimestamp(start, loc)
        used = self._cap_used(tenant.id, now.strftime("%Y-%m-%d"), tenant.pool_only_cap)
        if used < tenant.daily_request_limit:
            return False, None
        next_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + _dt.timedelta(days=1)
        err = TenantLimitError((next_midnight - now).total_seconds())
        if not tenant.pool_only_cap:
            raise err
        return True, err

    # Requests toward the cap are counted per day of the TENANT, in rows of their own. The normal usage
    # rows cannot be used for this: they are kept per day of the PROVIDER, and the two dates differ for up
    # to a day (a provider that resets at Pacific midnight is on yesterday's date for hours after the
    # tenant's midnight). Tenant ids start with a letter or digit, so these names cannot clash with one.
    _CAP_ALL = "_cap:"    # every attempt
    _CAP_POOL = "_pool:"  # answered by the shared pool

    def _cap_used(self, tenant_id: str, day: str, pool_only: bool) -> int:
        """How many requests counted toward the cap on a day of the tenant."""
        return self.store.tenant_day_usage((self._CAP_POOL if pool_only else self._CAP_ALL) + tenant_id, day)

    def _book_usage(self, tenant: Tenant, p: ProviderConfig, now: float, tokens: int, failed: bool) -> None:
        """Record one upstream attempt: for the provider's quota, the usage report and the tenant's cap."""
        import datetime as _dt
        errs = 1 if failed else 0
        day = _dt.datetime.fromtimestamp(now, loc_for(tenant.tz)).strftime("%Y-%m-%d")
        try:
            self.store.add_usage(tenant.id, p.id, day_of(p, now), 1, tokens, errs)
            self.store.add_usage(self._CAP_ALL + tenant.id, 0, day, 1, 0, errs)
            if not p.tenant_id and not failed:
                self.store.add_usage(self._CAP_POOL + tenant.id, 0, day, 1, 0, 0)
        except Exception as ex:  # noqa: BLE001
            self.logf("airouter: saving usage failed: %s", ex)

    def _record_failure(self, picked: "Candidate", err: Exception, now: float,
                        attempts: list[Attempt], failed: set[int]) -> tuple[str, int]:
        """Classify an upstream failure, apply the cooldown, persist long pauses and record the attempt.

        Shared by generate, speak, transcribe and embed.
        """
        kind, status = classify_failure(err=err, cfg=picked.cfg, state=picked.state, now=now, logf=self.logf)
        if picked.state.dead_until > now:  # persist long pauses so other processes / restarts respect them
            try:
                self.store.set_pause(picked.cfg.id, picked.state.dead_until, picked.state.dead_reason)
            except Exception:  # noqa: BLE001
                pass
        attempts.append(Attempt(provider=picked.cfg.name, error=str(err), status=status, kind=kind))
        failed.add(picked.cfg.id)
        return kind, status

    # ---- hydrate / acquire ----------------------------------------------
    def _hydrate(self, p: ProviderConfig, st: ProviderState, now: float) -> None:
        if not st.loaded:
            st.loaded = True
            until, why = self.store.get_pause(p.id)
            if until > now:
                st.dead_until = until
                st.dead_reason = why
        day = day_of(p, now)
        if st.day != day:
            # New day in the provider's timezone -> counters reset to whatever the
            # store has accumulated for the new day (usually 0).
            req, tok = self.store.provider_day_usage(p.id, day)
            st.day = day
            st.requests_today = req
            st.tokens_today = tok
            st.audio_sec_today = 0  # store doesn't persist audio seconds separately

    def _acquire(self, p: ProviderConfig, st: ProviderState, now: float) -> tuple[bool, float, bool, str]:
        """Check every limit and, if the provider can take a request now, reserve a slot.

        Returns ``(ok, wait_seconds, daily, reason)``.
        """
        with st.mu:
            self._hydrate(p, st, now)
            if now < st.dead_until:
                return False, st.dead_until - now, True, st.dead_reason
            rpd = st.eff_rpd(p)
            if rpd > 0 and st.requests_today >= rpd:
                return False, until_reset(p, now), True, "daily request limit reached"
            if now < st.cool_until:
                return False, st.cool_until - now, False, "cooling down"
            if st.inflight >= p.workers:
                return False, 0.25, False, "busy"
            # RPM: rolling 60-second window of request count.
            cutoff = now - 60
            kept = [h for h in st.hits if h.at > cutoff]
            st.hits = kept
            if p.rpm > 0 and len(st.hits) >= max(1, p.rpm * 9 // 10):
                wait = (st.hits[0].at + 60) - now
                return False, wait, False, "per-minute request limit"
            # TPM: rolling 60-second window of token count (only if TPM is set).
            if st.upstream and st.upstream.remaining_tokens >= 0 and st.upstream.reset_tokens > 0:
                est = st.avg_tokens or DEFAULT_TOKEN_GUESS
                clear = st.upstream.at + st.upstream.reset_tokens
                if now < clear and st.upstream.remaining_tokens < est + st.inflight * est:
                    return False, (clear - now) + 0.2, False, "provider reports no tokens left this minute"
            tpm = st.eff_tpm(p)
            if tpm > 0 and st.hits:
                est = st.avg_tokens or DEFAULT_TOKEN_GUESS
                sum_tok = sum(h.tokens for h in st.hits)
                if sum_tok + est > tpm * 9 // 10:
                    wait = (st.hits[0].at + 60) - now
                    return False, wait, False, "per-minute token limit"
            # ASH: rolling 1-hour window of audio seconds (TTS/STT only).
            if p.ash > 0:
                hour_cutoff = now - 3600
                kept_audio = [h for h in st.audio_hits if h.at > hour_cutoff]
                st.audio_hits = kept_audio
                sum_secs = sum(h.secs for h in kept_audio)
                est = st.avg_audio_secs or DEFAULT_AUDIO_SEC_GUESS
                if sum_secs + est > p.ash * 9 // 10:
                    if st.audio_hits:
                        wait = (st.audio_hits[0].at + 3600) - now
                    else:
                        wait = 3600
                    return False, wait, False, "per-hour audio seconds limit"
            # ASD: daily audio seconds total (TTS/STT only).
            if p.asd > 0:
                est = st.avg_audio_secs or DEFAULT_AUDIO_SEC_GUESS
                if st.audio_sec_today + est > p.asd * 9 // 10:
                    return False, until_reset(p, now), True, "daily audio seconds limit"
            # Reserve the slot. The est token count is refined in release() when
            # the real response arrives.
            est = st.avg_tokens or DEFAULT_TOKEN_GUESS
            st.inflight += 1
            st.requests_today += 1
            st.hits.append(RequestHit(at=now, tokens=est))
            return True, 0.0, False, ""

    # ---- generate --------------------------------------------------------
    def generate(self, req: Request) -> Response:
        """Send a prompt to the best available provider, failing over on errors and limits.

        With history on, the request and its answer are saved (see :class:`HistoryOptions`),
        and ``Request.history_turns`` can bring earlier turns of a conversation back as context.
        """
        return _hist.generate_with_history(self, req)

    def _generate(self, req: Request) -> Response:
        start = self.now()
        if not req.tenant_id:
            req.tenant_id = DEFAULT_TENANT_ID
        tenant = self.store.tenant_by_id(req.tenant_id)
        if tenant is None:
            raise ErrUnknownTenant()
        if tenant.disabled:
            raise ErrTenantDisabled()
        own_only, cap_err = self._cap_gate(tenant, start)
        msgs = _build_messages(req)
        cands = self._candidates(req)
        if own_only:
            cands = only_own(cands)
            if not cands:
                assert cap_err is not None
                raise cap_err  # nothing of the tenant's own to fall back on
        aset = new_attach_set(msgs)
        if aset.has() and cands:  # only models that can take the files, best fit first
            cands = _caps_mod.filter_by_attachments(self, cands, aset, req.attach_mode, start)
        if not cands:
            raise ErrNoProviders()

        # Streaming: remember whether any text reached the caller. After that, a failing provider
        # cannot be swapped for another one (the caller holds half an answer).
        emitted = False
        on_token = req.on_token
        if on_token is not None:
            def _emit(piece: str) -> None:
                nonlocal emitted
                emitted = True
                on_token(piece)
            req = dataclasses.replace(req, on_token=_emit)

        attempts: list[Attempt] = []
        failed: set[int] = set()
        deadline = start + (req.max_wait or self.max_wait)
        request_deadline = start + self.request_timeout

        while True:
            now = self.now()
            picked: Optional[Candidate] = None
            min_wait = float("inf")
            reasons: dict[str, str] = {}
            all_daily = True
            remaining = 0

            for c in cands:
                if c.cfg.id in failed:
                    continue
                remaining += 1
                if not c.cfg.has_key():
                    reasons[c.cfg.name] = f"no API key (set ${c.cfg.api_key_env} or store one: airouter provider set-key)"
                    continue
                ok, wait, daily, why = self._acquire(c.cfg, c.state, now)
                if ok:
                    picked = c
                    break
                reasons[c.cfg.name] = why
                if not daily:
                    all_daily = False
                if wait < min_wait:
                    min_wait = wait

            if picked is None:
                if remaining == 0 or (failed and all_daily):
                    raise _all_failed(attempts)
                if all_daily or (now + min_wait) > deadline or now > request_deadline:
                    if now > request_deadline:
                        raise ErrTimeout()
                    if min_wait == float("inf"):
                        min_wait = 3600
                    raise ExhaustedError(min_wait, reasons)
                # Wait briefly for the soonest provider.
                time.sleep(min(min_wait + 0.02, deadline - now))
                continue

            text, tokens, hdr, handled, err = self._call_provider(picked.cfg, msgs, req, aset)
            out: Optional[Response] = None
            if err is None:
                out = Response(
                    text=text,
                    provider=picked.cfg.name,
                    model=picked.cfg.model,
                    tokens=tokens,
                    own=bool(picked.cfg.tenant_id),
                    attachments=handled,
                )
                if req.json:
                    j, ok = _extract_json(text)
                    if ok:
                        out.json = j
                    else:
                        err = BadResponseError("model did not return valid JSON")
                elif not text.strip():
                    err = BadResponseError("empty response")
            used_tokens = tokens if err is None else 0
            picked.state.release(now, used_tokens)
            observe_rate_headers(
                headers=hdr, base_url=picked.cfg.base_url, state=picked.state,
                cfg=picked.cfg, now=now, store=self.store, logf=self.logf,
            )
            self._book_usage(tenant, picked.cfg, now, used_tokens, err is not None)
            if err is None:
                picked.state.mark_success()
                if req.on_token is not None and not emitted:  # a path that cannot stream (e.g. native file input)
                    req.on_token(out.text)
                out.latency_ms = int((self.now() - start) * 1000)
                out.attempts = attempts
                return out
            if now > request_deadline:
                raise ErrTimeout()
            if emitted:
                attempts.append(Attempt(provider=picked.cfg.name, error=str(err), kind="stream"))
                raise AllFailedError(attempts, f"{picked.cfg.name} stopped in the middle of the answer: {err}") from err
            if aset.has() and _caps_mod.attachment_refusal(err):
                # The model cannot take a kind of file we sent it natively. Remember that for a few
                # hours and try the next model; this is not an outage, so the provider is not punished.
                sent = [_caps_mod.cap_for(h.kind) for h in handled if h.handling == "native"]
                if sent:
                    _caps_mod.learn_unsupported(self, picked.cfg.id, sent, now)
                    attempts.append(Attempt(provider=picked.cfg.name, error=str(err),
                                            status=err.code if isinstance(err, HTTPError) else 0,
                                            kind=_caps_mod.KIND_UNSUPPORTED_INPUT))
                    failed.add(picked.cfg.id)
                    continue
            self._record_failure(picked, err, now, attempts, failed)

    # ---- speak -----------------------------------------------------------
    def speak(self, req) -> "Any":
        """Text to audio. With history on, the text and voice are saved (never the audio)."""
        return _hist.speak_with_history(self, req)

    def _speak(self, req) -> "Any":
        from .speak import speak as _speak
        return _speak(self, req)

    # ---- transcribe ------------------------------------------------------
    def transcribe(self, req) -> "Any":
        """Audio to text. With history on, file name, size and transcript are saved (never the audio)."""
        return _hist.transcribe_with_history(self, req)

    def _transcribe(self, req) -> "Any":
        from .transcribe import transcribe as _transcribe
        return _transcribe(self, req)

    # ---- embed -----------------------------------------------------------
    def embed(self, req) -> "Any":
        """Texts to vectors. With history on, only counts are saved (not texts or vectors)."""
        return _hist.embed_with_history(self, req)

    def _embed(self, req) -> "Any":
        from .embed import embed as _embed
        return _embed(self, req)

    # ---- voices (ElevenLabs) ---------------------------------------------
    def list_voices(self, tenant_id: str = "", provider: str = "", search: str = ""):
        """Voices this tenant can speak (never another tenant's clones)."""
        return _voices_mod.list_voices(self, tenant_id, provider, search)

    def clone_voice(self, req):
        """Instant Voice Cloning; the caller must set ``consent_confirmed``."""
        return _voices_mod.clone_voice(self, req)

    def delete_voice(self, tenant_id: str, voice_id: str) -> None:
        return _voices_mod.delete_voice(self, tenant_id, voice_id)

    def share_voice(self, tenant_id: str, voice_id: str, shared: bool) -> None:
        return _voices_mod.share_voice(self, tenant_id, voice_id, shared)

    # ---- history ---------------------------------------------------------
    def history_enabled(self) -> bool:
        return self._hist.opts.enabled

    def list_history(self, q):
        return _hist.list_history(self, q)

    def get_history(self, tenant_id: str, id: str):
        return _hist.get_history(self, tenant_id, id)

    def delete_history(self, tenant_id: str, d):
        return _hist.delete_history(self, tenant_id, d)

    def conversations(self, tenant_id: str = "", limit: int = 0):
        return _hist.conversations(self, tenant_id, limit)

    def conversation(self, tenant_id: str, id: str):
        return _hist.conversation(self, tenant_id, id)

    def conversation_summary(self, tenant_id: str, id: str):
        """The saved summary of a conversation, or None."""
        from .router_context import conversation_summary as _cs
        return _cs(self, tenant_id, id)

    def summarize_conversation(self, tenant_id: str, id: str, keep: int = 0):
        """Summarize a conversation now, keeping the last ``keep`` turns out of the summary."""
        from .router_context import summarize_conversation as _sc
        return _sc(self, tenant_id, id, keep)

    def fork_conversation(self, tenant_id: str, from_id: str, new_id: str):
        """Start a new conversation that carries the old one forward as a summary."""
        from .router_context import fork_conversation as _fc
        return _fc(self, tenant_id, from_id, new_id)

    def purge_history(self, older_than: float) -> int:
        return _hist.purge_history(self, older_than)

    def set_tenant_history(self, tenant_id: str, enabled: bool) -> None:
        return _hist.set_tenant_history(self, tenant_id, enabled)

    # ---- admin (forward decls; impl in router_admin.py) -----------------
    def tenant_overview(self, tenant_id: str = ""):
        """Cap, usage and live provider state of one tenant in one call (for dashboards)."""
        return _overview_mod.tenant_overview(self, tenant_id)

    def update_tenant_cap(self, id: str, daily_limit: int, pool_only: bool, disabled: bool) -> Tenant:
        """Change a tenant's daily request cap, what it counts (pool_only), or disable it."""
        return _overview_mod.update_tenant_cap(self, id, daily_limit, pool_only, disabled)

    def create_tenant(self, t: Tenant) -> tuple[Tenant, str]:
        from .router_admin import create_tenant as _ct
        return _ct(self, t)

    def authenticate(self, key: str) -> Tenant:
        from .router_admin import authenticate as _au
        return _au(self, key)

    def update_tenant_profile(self, id: str, name: str, tz: str) -> Tenant:
        from .router_admin import update_tenant_profile as _ut
        return _ut(self, id, name, tz)

    def rotate_tenant_key(self, tenant_id: str) -> str:
        from .router_admin import rotate_tenant_key as _rt
        return _rt(self, tenant_id)

    def save_provider(self, p: ProviderConfig) -> None:
        from .router_admin import save_provider as _sp
        return _sp(self, p)

    def delete_provider(self, id: int) -> None:
        from .router_admin import delete_provider as _dp
        return _dp(self, id)

    def clear_pause(self, id: int) -> None:
        from .router_admin import clear_pause as _cp
        return _cp(self, id)

    def set_disabled(self, id: int, disabled: bool) -> None:
        from .router_admin import set_disabled as _sd
        return _sd(self, id, disabled)

    def set_provider_key(self, id: int, key: str) -> None:
        from .router_admin import set_provider_key as _sk
        return _sk(self, id, key)

    def add_shared_catalog(self, preset_name: str, api_key: str, models: Optional[list[str]] = None):
        """Add catalog models of one preset to the shared pool with a pasted key. ``(added, skipped)``."""
        from .router_admin import add_shared_catalog as _as
        return _as(self, preset_name, api_key, models or [])

    def update_provider_limits(self, id: int, l: "TenantLimits") -> None:
        """Change limits, workers and priority of any provider (operator side)."""
        from .router_admin import update_provider_limits as _up
        return _up(self, id, l)

    def allows_custom_base_url(self) -> bool:
        """Whether tenants may add models with any base URL."""
        return self.tpolicy.allow_custom_base_url

    def bootstrap_providers(self, overwrite: bool = False, only_preset: str = "",
                            categories: Optional[list[str]] = None) -> tuple[list[str], list[str]]:
        return self.bootstrap_providers_opts(BootstrapOptions(
            overwrite=overwrite, preset=only_preset, categories=categories))

    def bootstrap_providers_opts(self, o: "BootstrapOptions") -> tuple[list[str], list[str]]:
        from .router_admin import bootstrap_providers_opts as _bp
        return _bp(self, o)

    # ---- status / usage (forward decls; impl in router_status.py) -------
    def status(self, tenant_id: str = "") -> list:
        from .router_status import status as _st
        return _st(self, tenant_id)

    def usage(self, tenant_id: str, day: str = ""):
        from .router_status import usage as _us
        return _us(self, tenant_id, day)

    # ---- tenantprov (forward decls; impl in router_tenantprov.py) -------
    def list_tenant_providers(self, tenant_id: str):
        from .router_tenantprov import list_tenant_providers as _lt
        return _lt(self, tenant_id)

    def export_tenant_providers(self, tenant_id: str) -> list[ProviderConfig]:
        from .router_tenantprov import export_tenant_providers as _et
        return _et(self, tenant_id)

    def add_tenant_provider(self, tenant_id: str, in_: ProviderConfig):
        from .router_tenantprov import add_tenant_provider as _at
        return _at(self, tenant_id, in_)

    def import_tenant_providers(self, tenant_id: str, in_: list[ProviderConfig]):
        from .router_tenantprov import import_tenant_providers as _it
        return _it(self, tenant_id, in_)

    def add_tenant_catalog(self, tenant_id: str, preset_name: str, api_key: str, models: list[str]):
        from .router_tenantprov import add_tenant_catalog as _ac
        return _ac(self, tenant_id, preset_name, api_key, models)

    def update_tenant_limits(self, tenant_id: str, id: int, l: "TenantLimits") -> None:
        from .router_tenantprov import update_tenant_limits as _ul
        return _ul(self, tenant_id, id, l)

    def set_tenant_provider_key(self, tenant_id: str, id: int, key: str) -> None:
        from .router_tenantprov import set_tenant_provider_key as _tk
        return _tk(self, tenant_id, id, key)

    def set_tenant_provider_disabled(self, tenant_id: str, id: int, disabled: bool) -> None:
        from .router_tenantprov import set_tenant_provider_disabled as _td
        return _td(self, tenant_id, id, disabled)

    def reset_tenant_provider(self, tenant_id: str, id: int) -> None:
        from .router_tenantprov import reset_tenant_provider as _rt
        return _rt(self, tenant_id, id)

    def delete_tenant_provider(self, tenant_id: str, id: int) -> None:
        from .router_tenantprov import delete_tenant_provider as _dt
        return _dt(self, tenant_id, id)

    def ollama_models(self) -> list:
        from .router_tenantprov import ollama_models as _om
        return _om(self)

    def add_tenant_ollama(self, tenant_id: str, models: list[str]):
        from .router_tenantprov import add_tenant_ollama as _ao
        return _ao(self, tenant_id, models)

    # ---- single upstream call (forward decl; impl in router_client.py) --
    def _call_provider(self, p: ProviderConfig, msgs: list[Message], req: Request, aset=None):
        from .router_client import call_provider
        return call_provider(self, p, msgs, req, aset)

    # ---- capabilities ----------------------------------------------------
    def set_provider_caps(self, id: int, caps: list[str]) -> None:
        """Set a model's capabilities by hand (never overwritten by discovery); [] means text only."""
        return _caps_mod.set_provider_caps(self, id, caps)

    def reset_provider_caps(self, id: int) -> None:
        """Go back to automatic capabilities (built-in guess or discovery)."""
        return _caps_mod.reset_provider_caps(self, id)

    def discover_caps(self, id: int, force: bool = False) -> tuple[list[str], str]:
        """Ask the provider what the model can take and save it. Returns ``(caps, source)``."""
        return _caps_mod.discover_provider_caps(self, id, force)

    def set_tenant_provider_caps(self, tenant_id: str, id: int, caps: list[str]) -> None:
        from .router_tenantprov import _owned_provider
        _owned_provider(self, tenant_id, id)
        return self.set_provider_caps(id, caps)

    def reset_tenant_provider_caps(self, tenant_id: str, id: int) -> None:
        from .router_tenantprov import _owned_provider
        _owned_provider(self, tenant_id, id)
        return self.reset_provider_caps(id)

    def discover_tenant_caps(self, tenant_id: str, id: int, force: bool = False) -> tuple[list[str], str]:
        from .router_tenantprov import _owned_provider
        _owned_provider(self, tenant_id, id)
        return self.discover_caps(id, force)


# ---------------------------------------------------------------------------
# BootstrapOptions (forward decl; used by router_admin)
# ---------------------------------------------------------------------------


@dataclass
class BootstrapOptions:
    overwrite: bool = False
    preset: str = ""
    categories: Optional[list[str]] = None
    store_keys: bool = False
    keys: dict[str, str] = field(default_factory=dict)
    tenant_id: str = ""
    no_env: bool = False


@dataclass
class TenantLimits:
    rpm: Optional[int] = None
    rpd: Optional[int] = None
    tpm: Optional[int] = None
    workers: Optional[int] = None
    priority: Optional[int] = None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def only_own(cands: list[Candidate]) -> list[Candidate]:
    """Keep only the tenant's own providers."""
    return [c for c in cands if c.cfg.tenant_id]


def _build_messages(req: Request) -> list[Message]:
    msgs: list[Message] = []
    if req.system:
        msgs.append(Message(role="system", content=req.system))
    if req.messages:
        msgs.extend(req.messages)
    elif req.prompt:
        msgs.append(Message(role="user", content=req.prompt))
    if not any(m.role == "user" for m in msgs):
        raise BadRequestError("a prompt or at least one user message is required")
    if req.attachments:  # Request.attachments belong to the last user message
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].role == "user":
                msgs[i] = Message(msgs[i].role, msgs[i].content, list(msgs[i].attachments) + list(req.attachments))
                break
    return msgs


def _all_failed(attempts: list[Attempt]) -> AirouterError:
    """Build the right error once every candidate has failed.

    If every attempt was rejected as a bad request, that is the caller's
    fault (HTTP 400), not a provider outage (HTTP 502).
    """
    if attempts and all(a.kind == KIND_BAD_REQUEST for a in attempts):
        return BadRequestError(attempts[0].error, attempts)
    return AllFailedError(attempts)


def _extract_json(s: str) -> tuple[Any, bool]:
    """Pull a valid JSON value out of model output: handles ``` fences and surrounding chatter."""
    s = (s or "").strip()
    if s.startswith("```"):
        i = s.find("\n")
        if i >= 0:
            s = s[i + 1:]
        s = s.strip()
        if s.endswith("```"):
            s = s[:-3].strip()
    try:
        return _json.loads(s), True
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i = s.find(opener)
        j = s.rfind(closer)
        if i >= 0 and j > i:
            try:
                return _json.loads(s[i:j + 1]), True
            except ValueError:
                pass
    return None, False


def new(o: Options) -> Router:
    """Construct a Router. Also ensures the default tenant exists and does an initial Refresh."""
    return Router(o)


__all__ = [
    "HistoryOptions",
    "only_own",
    "Router",
    "Options",
    "TenantPolicy",
    "TenantLimits",
    "BootstrapOptions",
    "Candidate",
    "new",
]
