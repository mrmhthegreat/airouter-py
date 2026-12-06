"""Embeddings: texts to vectors through an OpenAI-compatible ``/embeddings`` endpoint.

Python port of ``pkg/router/embed.go``.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Optional

import requests

from .limiter import BadResponseError, day_of
from .ratelimit import parse_retry_after
from .types import (
    CATEGORY_EMBED,
    DEFAULT_TENANT_ID,
    Attempt,
    BadRequestError,
    EmbedRequest,
    EmbedResponse,
    ErrTenantDisabled,
    ErrUnknownTenant,
    ExhaustedError,
    HTTPError,
    ProviderConfig,
    Request,
    truncate,
)

if TYPE_CHECKING:  # pragma: no cover
    from .router import Router

# How many texts go to a provider in one HTTP request. A longer list is split into several
# requests to the SAME provider, so all vectors of one call always come from one model.
EMBED_BATCH_SIZE = 100
# Caps one embed call. Send big corpora in several calls.
MAX_EMBED_TEXTS = 2000


def check_embed_dims(vecs: list[list[float]], want: int) -> None:
    """Every vector must have the same size, and the requested one when ``dimensions`` was set.
    A mismatch is an unusable answer: the provider is skipped for this call without being punished."""
    if not vecs:
        raise BadResponseError("embeddings: no vectors in response")
    n = len(vecs[0])
    for i, v in enumerate(vecs):
        if len(v) != n:
            raise BadResponseError(f"embeddings: vector {i} has {len(v)} numbers, vector 0 has {n}")
    if want > 0 and n != want:
        raise BadResponseError(f"embeddings: provider returned {n} dimensions, {want} requested")


def call_embed(r: "Router", p: ProviderConfig, texts: list[str], dimensions: int):
    """Post ``{model, input:[...]}`` to ``{base}/embeddings`` in batches to the same provider.
    Returns ``(vectors, headers, error)`` with vectors in input order."""
    out: list[list[float]] = []
    hdr = None
    for i in range(0, len(texts), EMBED_BATCH_SIZE):
        vecs, h, err = _call_batch(r, p, texts[i:i + EMBED_BATCH_SIZE], dimensions)
        if h is not None:
            hdr = h
        if err is not None:
            return [], hdr, err
        out.extend(vecs)
    return out, hdr, None


def _call_batch(r: "Router", p: ProviderConfig, texts: list[str], dimensions: int):
    body: dict = {"model": p.model, "input": texts}
    if dimensions > 0:
        body["dimensions"] = dimensions
    headers = {"Content-Type": "application/json"}
    if p.resolve_key():
        headers["Authorization"] = f"Bearer {p.resolve_key()}"
    try:
        resp = r.session.post(p.base_url + "/embeddings", json=body, headers=headers, timeout=30)
    except requests.RequestException as e:
        return [], None, e
    hdr = dict(resp.headers)
    if resp.status_code // 100 != 2:
        ra = parse_retry_after(resp.headers.get("Retry-After", ""), r.now())
        return [], hdr, HTTPError(code=resp.status_code, body=resp.text[:32768], retry_after=ra, headers=hdr)
    try:
        data = resp.json().get("data")
        if not isinstance(data, list):
            raise ValueError("no data")
    except (ValueError, AttributeError):
        return [], hdr, BadResponseError("bad embeddings response: " + truncate(resp.text, 200))
    if len(data) != len(texts):
        return [], hdr, BadResponseError(f"embeddings: got {len(data)} vectors for {len(texts)} texts")
    vecs: list[Optional[list[float]]] = [None] * len(texts)
    for i, d in enumerate(data):
        idx = d.get("index", i) if isinstance(d, dict) else i
        if not isinstance(idx, int) or idx < 0 or idx >= len(vecs) or vecs[idx] is not None:
            idx = i  # no usable index: keep response order
        emb = d.get("embedding") if isinstance(d, dict) else None
        if not emb:
            return [], hdr, BadResponseError("embeddings: empty vector in response")
        vecs[idx] = [float(x) for x in emb]
    return [v for v in vecs if v is not None], hdr, None


def embed(r: "Router", req: EmbedRequest) -> EmbedResponse:
    """Turn texts into embedding vectors.

    Picks an embedding-capable provider (category ``embed``) and on failure fails over to the
    next provider, like ``generate``. The tenant's daily cap and own-key rules apply as for chat.

    IMPORTANT for vector search: vectors from different models (or of different sizes) cannot be
    compared. Failover can switch models in the middle of your data, so either configure ONE
    embedding model, pin it with ``EmbedRequest.provider``, or set ``EmbedRequest.dimensions`` so a
    provider that answers with another size is skipped. Store ``EmbedResponse.model`` and
    ``.dimensions`` with your index.
    """
    start = r.now()
    if not req.tenant_id:
        req.tenant_id = DEFAULT_TENANT_ID
    if not req.texts:
        raise BadRequestError("EmbedRequest.texts is required")
    if len(req.texts) > MAX_EMBED_TEXTS:
        raise BadRequestError(f"at most {MAX_EMBED_TEXTS} texts per call (got {len(req.texts)}); send them in several calls")
    if req.dimensions < 0:
        raise BadRequestError("dimensions must be 0 or more")
    chars = 0
    for i, t in enumerate(req.texts):
        if not str(t).strip():  # providers answer 400 for an empty input and the whole batch is lost
            raise BadRequestError(f"text {i} is empty")
        chars += len(t)
    tokens = chars // 4 + len(req.texts)  # rough estimate: ~4 characters per token

    tenant = r.store.tenant_by_id(req.tenant_id)
    if tenant is None:
        raise ErrUnknownTenant()
    if tenant.disabled:
        raise ErrTenantDisabled()
    own_only, cap_err = r._cap_gate(tenant, start)
    cands = r._candidates(Request(tenant_id=req.tenant_id, provider=req.provider, category=CATEGORY_EMBED))
    if own_only:
        from .router import only_own
        cands = only_own(cands)
        if not cands:
            assert cap_err is not None
            raise cap_err
    if not cands:
        raise RuntimeError('airouter: no embedding providers configured (add a provider with category "embed")')

    attempts: list[Attempt] = []
    failed: set[int] = set()
    deadline = start + (req.max_wait or r.max_wait)
    hard_deadline = start + r.request_timeout if r.request_timeout > 0 else float("inf")

    while True:
        now = r.now()
        picked = None
        min_wait = float("inf")
        reasons: dict[str, str] = {}
        remaining = 0
        for c in cands:
            if c.cfg.id in failed:
                continue
            remaining += 1
            if not c.cfg.has_key():
                reasons[c.cfg.name] = f"no API key (set ${c.cfg.api_key_env})"
                continue
            ok, wait, _daily, why = r._acquire(c.cfg, c.state, now)
            if ok:
                picked = c
                break
            reasons[c.cfg.name] = why
            min_wait = min(min_wait, wait)
        if picked is None:
            if remaining == 0 and attempts:  # every provider was tried and failed
                from .router import _all_failed
                raise _all_failed(attempts)
            if now + min_wait > deadline or now > hard_deadline:
                raise ExhaustedError(3600 if min_wait == float("inf") else min_wait, reasons)
            time.sleep(min(min_wait + 0.02, max(0.0, deadline - now)))
            continue

        vecs, hdr, err = call_embed(r, picked.cfg, req.texts, req.dimensions)
        if err is None:
            try:
                check_embed_dims(vecs, req.dimensions)
            except BadResponseError as e:
                err = e
        picked.state.release(tokens)
        if hdr:
            from .limiter import observe_rate_headers
            observe_rate_headers(headers=hdr, base_url=picked.cfg.base_url, state=picked.state, cfg=picked.cfg,
                                 now=r.now(), store=r.store, logf=r.logf)
        try:
            r.store.add_usage(req.tenant_id, picked.cfg.id, day_of(picked.cfg, now), 1, tokens, 0 if err is None else 1)
        except Exception:  # noqa: BLE001
            pass
        if err is None:
            return EmbedResponse(vectors=vecs, dimensions=len(vecs[0]), tokens=tokens, provider=picked.cfg.name,
                                 model=picked.cfg.model, own=bool(picked.cfg.tenant_id),
                                 latency_ms=int((r.now() - start) * 1000), attempts=attempts)
        if now > hard_deadline:
            raise TimeoutError("airouter: request timed out")
        r._record_failure(picked, err, now, attempts, failed)


__all__ = ["embed", "EMBED_BATCH_SIZE", "MAX_EMBED_TEXTS"]
