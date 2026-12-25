"""Helpers used by every group of HTTP routes: errors as responses, who is calling, and reading JSON bodies."""
from __future__ import annotations

import secrets
from typing import Any

from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse

from . import types as _types
from .router import Router
from .router_status import status as _status
from .types import (
    CATEGORY_TEXT,
    DEFAULT_TENANT_ID,
    AirouterError,
    AllFailedError,
    BadRequestError,
    ErrBadRequest,
    ErrConflict,
    ErrNoProviders,
    ErrNotFound,
    ErrTenantDisabled,
    ErrTimeout,
    ErrUnauthorized,
    ErrUnknownTenant,
    ExhaustedError,
    ErrConsentRequired,
    ErrVoiceCloneNotAllowed,
    ErrVoiceNotFound,
    NoCapableProviderError,
    TenantLimitError,
)


def _map_err(err: Exception) -> tuple[int, str, dict[str, Any]]:
    """Map a router error to ``(HTTP status, OpenAI-style error type, extra fields)``."""
    if isinstance(err, NoCapableProviderError):
        return 400, "no_capable_model", {"needs": err.needs, "reasons": err.reasons}
    if isinstance(err, ExhaustedError):
        return 503, "providers_busy", {
            "retry_after_seconds": int(err.retry_after) + 1,
            "reasons": err.reasons,
        }
    if isinstance(err, TenantLimitError):
        return 429, "rate_limit", {"retry_after_seconds": int(err.retry_after) + 1}
    if isinstance(err, ErrConflict):
        return 409, "conflict", {}
    if isinstance(err, BadRequestError):
        return 400, "bad_request", {"attempts": [a.to_dict() for a in err.attempts]} if err.attempts else {}
    if isinstance(err, ErrBadRequest):
        return 400, "bad_request", {}
    if isinstance(err, AllFailedError):
        return 502, "upstream_error", {"attempts": [a.to_dict() for a in err.attempts]}
    if isinstance(err, ErrTimeout):
        return 504, "timeout", {}
    if isinstance(err, ErrNoProviders):
        return 503, "no_providers", {}
    if isinstance(err, (ErrUnauthorized, ErrUnknownTenant)):
        return 401, "unauthorized", {}
    if isinstance(err, ErrTenantDisabled):
        return 403, "forbidden", {}
    if isinstance(err, ErrVoiceNotFound):
        return 404, "voice_not_found", {}
    if isinstance(err, ErrConsentRequired):
        return 400, "consent_required", {}
    if isinstance(err, ErrVoiceCloneNotAllowed):
        return 403, "forbidden", {}
    if isinstance(err, ErrNotFound):
        return 404, "not_found", {}
    if isinstance(err, ValueError):  # input that did not pass validation
        return 400, "bad_request", {}
    return 500, "internal_error", {}


def _err_response(err: Exception, *, oai_shape: bool = False) -> JSONResponse:
    code, typ, extra = _map_err(err)
    headers = {}
    ra = extra.get("retry_after_seconds")
    if ra and ra > 0:
        headers["Retry-After"] = str(ra)
    if oai_shape:
        body: dict[str, Any] = {
            "error": {"message": str(err), "type": typ, "code": code, "param": None}
        }
        if extra:
            body["airouter"] = extra
    else:
        body = {"error": str(err)}
        body.update(extra)
    return JSONResponse(body, status_code=code, headers=headers)


def _bearer(req: StarletteRequest) -> str:
    h = req.headers.get("Authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return (req.headers.get("X-API-Key") or "").strip()


def _is_admin(router: Router, admin_token: str, req: StarletteRequest) -> bool:
    tok = _bearer(req)
    return bool(admin_token) and bool(tok) and secrets.compare_digest(tok, admin_token)


def _resolve_tenant(router: Router, admin_token: str, req: StarletteRequest):
    """Resolve the caller: a tenant key, or the admin token acting as X-Tenant-ID."""
    if _is_admin(router, admin_token, req):
        id = req.headers.get("X-Tenant-ID") or req.query_params.get("tenant") or DEFAULT_TENANT_ID
        t = router.store.tenant_by_id(id)
        if t is None:
            return None, _err_response(_types.ErrUnknownTenant())
        return t, None
    key = _bearer(req)
    if not key:
        return None, JSONResponse({"error": "missing api key (Authorization: Bearer <key>)"}, status_code=401)
    try:
        t = router.authenticate(key)
    except AirouterError as e:
        return None, _err_response(e)
    return t, None


def _resolve_model(router: Router, tenant_id: str, model: str, category: str) -> tuple[str, bool]:
    """Map an OpenAI ``model`` string to a provider name to pin."""
    m = (model or "").strip().lower()
    if m in ("", "auto", "airouter", "default"):
        return "", True
    for st in _status(router, tenant_id):
        cat = st.category or CATEGORY_TEXT
        if cat == category and (st.name == model or st.model == model):
            return st.name, True
    return "", False


async def _json_object(req: StarletteRequest) -> dict[str, Any]:
    """The JSON object in the request body; ``ValueError`` (HTTP 400) when it is something else."""
    try:
        body = await req.json()
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"invalid JSON body: {e}") from None
    if not isinstance(body, dict):
        raise ValueError("invalid JSON body: expected an object")
    return body
