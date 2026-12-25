"""Public data shapes used across the airouter package.

Defines provider configs, tenants, requests, responses and the error types returned by the
router. Keeping them in one small module lets ``store``, ``router``,
``preset`` and ``server`` share them without circular imports.
"""
from __future__ import annotations

import base64
import os
import re
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from urllib.parse import urlsplit
from typing import Any, Callable, Optional

DEFAULT_TENANT_ID = "default"

# Category constants — kept here (as well as in preset) so the router and
# callers can filter without importing preset.
CATEGORY_TEXT = "text"
CATEGORY_TTS = "tts"
CATEGORY_STT = "stt"
CATEGORY_EMBED = "embed"  # text embeddings (OpenAI-compatible /embeddings)

# ---- attachments -----------------------------------------------------------
ATTACH_IMAGE = "image"   # png, jpeg, gif, webp (needs a "vision" model)
ATTACH_PDF = "pdf"       # application/pdf (native on a "pdf" model, otherwise read as text)
ATTACH_AUDIO = "audio"   # wav, mp3, ... (needs an "audio" model)
ATTACH_TEXT = "text"     # txt, md, csv, json, code, html, docx ...: always read as text

HANDLED_NATIVE = "native"    # the model received the file itself
HANDLED_TEXT = "text"        # converted to text and put in the prompt
HANDLED_SKIPPED = "skipped"  # not used (see note)

ATTACH_MODE_AUTO = ""          # native when the model can, otherwise text (default)
ATTACH_MODE_NATIVE = "native"  # only models that take the file natively; never convert
ATTACH_MODE_TEXT = "text"      # convert PDFs/documents to text (images and audio stay native)

# ---- model capabilities ----------------------------------------------------
CAP_VISION = "vision"
CAP_PDF = "pdf"
CAP_AUDIO = "audio"

CAPS_MANUAL = "manual"          # set by a person: never overwritten
CAPS_DISCOVERED = "discovered"  # reported by the provider's own API
CAPS_PRESET = "preset"          # a built-in default for known models
CAPS_GUESSED = "guessed"        # a guess from the model name; corrected on refusal

# ---- history ---------------------------------------------------------------
HISTORY_CHAT = "chat"
HISTORY_SPEAK = "speak"
HISTORY_TRANSCRIBE = "transcribe"
HISTORY_EMBED = "embed"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AirouterError(Exception):
    """Base class for every typed airouter error."""


class ErrNoProviders(AirouterError):
    """No enabled provider matches the request (HTTP 503). ``hint`` says what to set up."""

    def __init__(self, hint: str = "") -> None:
        super().__init__("airouter: no enabled providers for this tenant" + (f": {hint}" if hint else ""))


class ErrUnknownTenant(AirouterError):
    def __init__(self) -> None:
        super().__init__("airouter: unknown tenant")


class ErrTenantDisabled(AirouterError):
    def __init__(self) -> None:
        super().__init__("airouter: tenant disabled")


class ErrUnauthorized(AirouterError):
    def __init__(self) -> None:
        super().__init__("airouter: invalid api key")


class ErrBadRequest(AirouterError):
    """Caller must fix the request (empty prompt, every provider rejected it)."""

    def __init__(self, message: str = "airouter: bad request") -> None:
        super().__init__(message)


class ErrTimeout(AirouterError):
    def __init__(self) -> None:
        super().__init__("airouter: request timed out")


class ErrNotFound(AirouterError):
    def __init__(self) -> None:
        super().__init__("not found")


class ErrConflict(AirouterError):
    """The thing to create already exists (for example a tenant id)."""

    def __init__(self, message: str = "") -> None:
        super().__init__("airouter: already exists" + (f": {message}" if message else ""))


class BadRequestError(AirouterError):
    """Every provider rejected the request itself (HTTP 400/413/422)."""

    def __init__(self, message: str, attempts: Optional[list["Attempt"]] = None) -> None:
        super().__init__("airouter: bad request: " + message)
        self.message = message
        self.attempts = attempts or []


class ExhaustedError(AirouterError):
    """Every provider is out of quota / cooling down right now."""

    def __init__(self, retry_after: float, reasons: Optional[dict[str, str]] = None) -> None:
        secs = int(retry_after)
        super().__init__(
            f"airouter: all providers are limited right now (retry in {secs}s)"
        )
        self.retry_after = retry_after
        self.reasons = reasons or {}


class AllFailedError(AirouterError):
    """Providers were tried and each one failed (network error, bad response, ...)."""

    def __init__(self, attempts: list["Attempt"], message: str = "") -> None:
        parts = [f"{a.provider}: {a.error}" for a in attempts]
        super().__init__(message or "airouter: all providers failed: " + "; ".join(parts))
        self.attempts = attempts


class TenantLimitError(AirouterError):
    """The tenant's own daily request cap is used up."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("airouter: tenant daily request limit reached")
        self.retry_after = retry_after


class HTTPError(AirouterError):
    """An upstream (provider) HTTP error, surfaced for inspection."""

    def __init__(
        self,
        code: int,
        body: str,
        retry_after: float = 0.0,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(f"HTTP {code}: {truncate(body, 200)}")
        self.code = code
        self.body = body
        self.retry_after = retry_after
        self.headers = headers or {}


class ErrConsentRequired(AirouterError):
    """Voice cloning needs the caller to confirm they have the speaker's permission."""

    def __init__(self) -> None:
        super().__init__(
            "airouter: voice cloning needs your confirmation that you have the speaker's "
            "permission (CLI: --consent, HTTP: consent=true, Python: consent_confirmed=True)"
        )


class ErrVoiceCloneNotAllowed(AirouterError):
    def __init__(self) -> None:
        super().__init__(
            "airouter: voice cloning needs your own ElevenLabs key "
            "(add one with: airouter provider add -preset elevenlabs)"
        )


class ErrVoiceNotFound(AirouterError):
    """No such voice for this tenant (also raised for another tenant's voice)."""

    def __init__(self) -> None:
        super().__init__("airouter: voice not found")


class NoCapableProviderError(AirouterError):
    """Attachments were sent but no model that can take them is available."""

    def __init__(self, needs: list[str], reasons: Optional[dict[str, str]] = None) -> None:
        self.needs = needs
        self.reasons = reasons or {}
        joined = ", ".join(needs)
        super().__init__(
            f"airouter: no model can take this request: it needs {joined}. Mark a model with that "
            f"capability (airouter provider caps ID {','.join(needs)}) or let airouter discover it "
            f"(airouter provider discover)"
        )


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


def truncate(s: str, n: int) -> str:
    """Trim ``s`` to ``n`` characters, appending ``...`` when it was longer."""
    s = (s or "").strip()
    if len(s) > n:
        return s[:n] + "..."
    return s


@dataclass
class Attachment:
    """One file sent with a message. ``data`` is raw bytes (base64 in JSON).

    URLs are never fetched: the server does not make requests on a caller's behalf.
    """

    filename: str = ""
    mime_type: str = ""  # optional: detected from the bytes when empty
    data: bytes = b""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.filename:
            out["filename"] = self.filename
        if self.mime_type:
            out["mime_type"] = self.mime_type
        if self.data:
            out["data"] = base64.b64encode(self.data).decode("ascii")
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Attachment":
        raw = d.get("data") or ""
        try:
            data = base64.b64decode(raw, validate=False) if isinstance(raw, str) else bytes(raw)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"attachment data is not valid base64: {e}") from e
        return cls(filename=d.get("filename", "") or "", mime_type=d.get("mime_type", "") or "", data=data)


@dataclass
class AttachmentResult:
    """What happened to one attachment (native, read as text, or skipped)."""

    kind: str = ""
    handling: str = ""
    filename: str = ""
    mime_type: str = ""
    size: int = 0
    sha256: str = ""
    chars: int = 0  # text handling: characters put in the prompt
    note: str = ""  # e.g. "truncated to 200000 characters", "scanned PDF: no text found"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "size": self.size, "handling": self.handling}
        for k in ("filename", "mime_type", "sha256", "chars", "note"):
            v = getattr(self, k)
            if v:
                out[k] = v
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AttachmentResult":
        return cls(**{k: d[k] for k in ("kind", "handling", "filename", "mime_type", "size", "sha256", "chars", "note") if k in d})


def normalize_caps(values: Optional[list[str]]) -> list[str]:
    """Lower-case, de-duplicate, sort and validate capabilities.

    ``image``/``images`` mean ``vision``; ``pdfs``/``document(s)`` mean ``pdf``;
    ``text`` and empty strings are ignored (every model reads text).
    """
    seen: set[str] = set()
    for item in values or []:
        for part in str(item).split(","):
            c = part.strip().lower()
            if c in ("", "text"):
                continue
            if c in ("image", "images"):
                c = CAP_VISION
            elif c in ("pdfs", "document", "documents"):
                c = CAP_PDF
            elif c not in (CAP_VISION, CAP_PDF, CAP_AUDIO):
                raise ValueError(f"unknown capability {c!r} (use vision, pdf, audio)")
            seen.add(c)
    return sorted(seen)


@dataclass
class Message:
    role: str  # system | user | assistant
    content: str
    attachments: list[Attachment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.attachments:
            out["attachments"] = [a.to_dict() for a in self.attachments]
        return out


@dataclass
class Attempt:
    provider: str
    error: str
    status: int = 0  # upstream HTTP status, when there was one
    kind: str = ""   # auth | rate_limit | daily_limit | billing | bad_request | timeout | transient | bad_response

    def to_dict(self) -> dict[str, Any]:
        out = {"provider": self.provider, "error": self.error}
        if self.status:
            out["status"] = self.status
        if self.kind:
            out["kind"] = self.kind
        return out


@dataclass
class Response:
    text: str = ""
    json: Any = None  # decoded JSON value when json was requested
    provider: str = ""
    model: str = ""
    tokens: int = 0
    latency_ms: int = 0
    own: bool = False  # True when the tenant's own provider key answered; False = shared pool
    attempts: list[Attempt] = field(default_factory=list)
    id: str = ""  # history entry id ("" when history is off): GET /v1/history/{id}
    attachments: list[AttachmentResult] = field(default_factory=list)
    # What earlier conversation was sent along (None when none was asked for).
    context: Optional["ContextInfo"] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "text": self.text,
            "provider": self.provider,
            "model": self.model,
            "tokens": self.tokens,
            "latency_ms": self.latency_ms,
            "own": self.own,
        }
        if self.json is not None:
            out["json"] = self.json
        if self.attempts:
            out["attempts"] = [a.to_dict() for a in self.attempts]
        if self.id:
            out["id"] = self.id
        if self.attachments:
            out["attachments"] = [a.to_dict() for a in self.attachments]
        if self.context is not None:
            out["context"] = self.context.to_dict()
        return out


@dataclass
class ContextInfo:
    """The earlier conversation that ``generate`` put in front of a request."""

    mode: str = ""              # recent | summary
    turns_sent: int = 0         # earlier turns sent word for word
    turns_summarized: int = 0   # earlier turns that the summary stands for
    summary_chars: int = 0
    chars_used: int = 0         # characters of earlier conversation sent
    limit: int = 0              # the budget that applied (Request.context_chars)
    trimmed: bool = False       # some earlier turns were left out to fit the budget
    new_summary: bool = False   # this request built or refreshed the summary
    warning: str = ""           # e.g. the summary could not be refreshed, older turns were left out instead

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"mode": self.mode, "turns_sent": self.turns_sent,
                               "chars_used": self.chars_used, "limit": self.limit}
        for k in ("turns_summarized", "summary_chars", "trimmed", "new_summary", "warning"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        return out


@dataclass
class ContextSummary:
    """The saved rolling summary of one conversation."""

    tenant_id: str = ""
    conversation_id: str = ""
    text: str = ""
    covers_until: str = ""  # history id of the newest turn the summary includes
    turns: int = 0          # how many turns it stands for
    updated_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tenant_id": self.tenant_id, "conversation_id": self.conversation_id,
                               "summary": self.text, "turns": self.turns, "updated_at": _iso_ns(self.updated_ns)}
        if self.covers_until:
            out["covers_until"] = self.covers_until
        return out


@dataclass
class Request:
    tenant_id: str = ""
    system: str = ""
    prompt: str = ""
    messages: list[Message] = field(default_factory=list)
    json: bool = False          # ask for (and validate) a JSON answer
    max_tokens: int = 0
    temperature: Optional[float] = None
    provider: str = ""          # pin one provider by name
    strategy: str = ""          # "priority" (default) | "spread"
    category: str = ""          # internal: filter providers by category; defaults to "text"
    max_wait: float = 0.0       # seconds to wait for a briefly rate-limited provider; 0 = router default
    # Files sent with the LAST user message (images, PDFs, audio, text, Word docs).
    attachments: list[Attachment] = field(default_factory=list)
    attach_mode: str = ""       # "" (auto) | "native" (never convert) | "text" (convert PDFs/docs)
    # History: conversation_id groups requests; history_turns > 0 puts the last N saved
    # turns in front of this request; no_history skips saving; metadata is saved with it.
    conversation_id: str = ""
    history_turns: int = 0
    no_history: bool = False
    metadata: dict[str, str] = field(default_factory=dict)
    # How earlier turns of the conversation are brought back (needs conversation_id and history on):
    #   "" or "recent"  the last history_turns turns, as they were (oldest dropped when over context_chars)
    #   "summary"       the last history_turns turns (default 6) word for word, everything older folded into
    #                   a short rolling summary that is saved with the conversation, so a long chat can go on
    context_mode: str = ""
    context_chars: int = 0  # most characters of earlier conversation to send (default 60000, at most 400000)
    # Called with each piece of the answer as it is generated (real streaming from providers that support
    # it), at least once before generate() returns. Once a piece was delivered, a provider that then fails is
    # NOT replaced by another one (the caller already has part of an answer). Not part of the JSON API.
    on_token: Optional[Callable[[str], None]] = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in ("tenant_id", "system", "prompt", "max_tokens", "provider", "strategy", "category",
                  "attach_mode", "conversation_id", "history_turns", "context_mode", "context_chars"):
            v = getattr(self, k)
            if v:
                out[k] = v
        if self.messages:
            out["messages"] = [m.to_dict() for m in self.messages]
        if self.json:
            out["json"] = True
        if self.temperature is not None:
            out["temperature"] = self.temperature
        if self.attachments:
            out["attachments"] = [a.to_dict() for a in self.attachments]
        if self.no_history:
            out["no_history"] = True
        if self.metadata:
            out["metadata"] = dict(self.metadata)
        return out


@dataclass
class SpeakRequest:
    tenant_id: str = ""
    text: str = ""
    voice: str = ""
    format: str = ""            # wav (default), mp3, pcm
    language: str = ""
    provider: str = ""
    conversation_id: str = ""
    no_history: bool = False
    max_wait: float = 0.0
    # ElevenLabs only (ignored by other providers). ``voice`` may be a voice id OR a voice
    # name, looked up case-insensitively among the voices this tenant can use.
    model: str = ""                              # per-request model, e.g. "eleven_flash_v2_5"
    voice_settings: Optional["VoiceSettings"] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"text": self.text}
        for k in ("voice", "format", "language", "provider", "conversation_id", "model"):
            v = getattr(self, k)
            if v:
                out[k] = v
        if self.no_history:
            out["no_history"] = True
        if self.voice_settings is not None:
            out["voice_settings"] = self.voice_settings.to_dict()
        return out


@dataclass
class SpeakResponse:
    audio: bytes = b""
    audio_b64: str = ""         # set only by HTTP JSON response shape
    content_type: str = ""
    format: str = ""
    provider: str = ""
    model: str = ""
    voice: str = ""
    latency_ms: int = 0
    own: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    id: str = ""

    def to_dict(self, include_audio_b64: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "content_type": self.content_type,
            "format": self.format,
            "provider": self.provider,
            "own": self.own,
            "model": self.model,
        }
        if self.id:
            out["id"] = self.id
        if self.voice:
            out["voice"] = self.voice
        out["latency_ms"] = self.latency_ms
        if self.attempts:
            out["attempts"] = [a.to_dict() for a in self.attempts]
        if include_audio_b64 and self.audio_b64:
            out["audio_base64"] = self.audio_b64
        return out


@dataclass
class TranscribeRequest:
    tenant_id: str = ""
    audio: bytes = b""
    filename: str = ""
    mime_type: str = ""
    language: str = ""
    prompt: str = ""
    provider: str = ""
    conversation_id: str = ""
    no_history: bool = False
    max_wait: float = 0.0


@dataclass
class TranscribeResponse:
    text: str = ""
    provider: str = ""
    model: str = ""
    language: str = ""
    latency_ms: int = 0
    own: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    id: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "text": self.text,
            "provider": self.provider,
            "own": self.own,
            "model": self.model,
        }
        if self.id:
            out["id"] = self.id
        if self.language:
            out["language"] = self.language
        out["latency_ms"] = self.latency_ms
        if self.attempts:
            out["attempts"] = [a.to_dict() for a in self.attempts]
        return out


# ---------------------------------------------------------------------------
# ProviderConfig / Tenant
# ---------------------------------------------------------------------------


def served_by(base_url: str, host: str) -> bool:
    """Whether a base URL belongs to a service: its host is ``host`` or a subdomain of it, or the URL goes through
    a proxy that has ``host`` as a part of the path. A name that only contains it does not count
    (``api.openai.com.example.net``)."""
    try:
        u = urlsplit((base_url or "").lower())
        name = u.hostname or ""
    except ValueError:
        return False
    return name == host or name.endswith("." + host) or host in u.path.split("/")


@dataclass
class ProviderConfig:
    """One model on one provider. Every entry has its OWN limits.

    """

    id: int = 0
    name: str = ""
    tenant_id: str = ""        # "" = shared by every tenant
    preset: str = ""           # input only: fills defaults from the catalog

    # Upstream connection
    kind: str = ""             # "openai" | "ollama"
    base_url: str = ""
    api_key_env: str = ""      # env var holding the key (preferred)
    api_key: str = ""          # or stored in the DB (never returned by the API)
    model: str = ""

    # Local limits
    priority: int = 0          # lower = tried first
    rpm: int = 0               # requests per minute (0 = no local cap)
    rpd: int = 0               # requests per day    (0 = no local cap)
    tpm: int = 0               # tokens per minute   (0 = no local cap)
    ash: int = 0               # audio seconds per hour (TTS/STT only)
    asd: int = 0               # audio seconds per day  (TTS/STT only)
    workers: int = 0           # max concurrent requests to this model

    # Behaviour flags
    reset_tz: str = ""
    json_mode: Optional[bool] = None    # None/True = send response_format json; False for Gemma
    system_role: Optional[bool] = None  # None/True = send system messages; False folds them
    category: str = ""                  # "text" (default) | "tts" | "stt"
    disabled: bool = False

    # Capabilities beyond text: "vision" (images), "pdf" (PDF files), "audio".
    # caps_source says where they came from: manual | discovered | preset | guessed.
    caps: list[str] = field(default_factory=list)
    caps_source: str = ""

    # Input-only seed
    used_today_hint: int = 0

    # ---- helpers ------------------------------------------------------------

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ProviderConfig":
        """Read a provider from JSON (API bodies, import files). Raises ``ValueError`` on wrong types."""
        if not isinstance(d, dict):
            raise ValueError("a provider must be a JSON object")
        kw: dict[str, Any] = {}
        for k in ("name", "tenant_id", "preset", "kind", "base_url", "api_key_env", "api_key", "model",
                  "reset_tz", "category"):
            v = d.get(k)
            if v is None:
                continue
            if not isinstance(v, str):
                raise ValueError(f"{k} must be text")
            kw[k] = v
        for k in ("id", "priority", "rpm", "rpd", "tpm", "ash", "asd", "workers", "used_today_hint"):
            try:
                kw[k] = int(d.get(k) or 0)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a whole number") from None
        for k in ("json_mode", "system_role"):
            v = d.get(k)
            if v is not None and not isinstance(v, bool):
                raise ValueError(f"{k} must be true or false")
            kw[k] = v
        caps = d.get("caps") or []
        if not isinstance(caps, list):
            raise ValueError("caps must be a list")
        return cls(disabled=bool(d.get("disabled", False)), caps=[str(c) for c in caps], **kw)

    def resolve_key(self) -> str:
        """Prefer the env var, fall back to the literal ``api_key``."""
        if self.api_key_env:
            v = os.environ.get(self.api_key_env, "")
            if v:
                return v
        return self.api_key

    def needs_key(self) -> bool:
        return self.kind != "ollama"

    def has_key(self) -> bool:
        return (not self.needs_key()) or self.resolve_key() != ""

    def key_source(self) -> str:
        if self.api_key_env and os.environ.get(self.api_key_env, ""):
            return "env"
        if self.api_key:
            return "db"
        if not self.needs_key():
            return "not needed"
        return "none"

    def key_hint(self) -> str:
        k = self.resolve_key()
        if len(k) < 8:
            return ""
        return "..." + k[-4:]

    def has_cap(self, c: str) -> bool:
        return c in self.caps

    def use_json_mode(self) -> bool:
        return self.json_mode is None or self.json_mode

    def use_system_role(self) -> bool:
        return self.system_role is None or self.system_role

    def validate(self) -> None:
        """Normalise fields and raise ``ValueError`` if required fields are missing."""
        self.name = self.name.strip()
        self.kind = self.kind.strip().lower()
        if not self.name:
            raise ValueError("name is required")
        if self.kind not in ("openai", "ollama"):
            raise ValueError(f"kind must be openai or ollama, got {self.kind!r}")
        if not self.base_url and self.kind == "ollama":
            self.base_url = "http://localhost:11434"
        if not self.base_url:
            raise ValueError("base_url is required")
        if not self.model:
            raise ValueError("model is required (copy the exact id from the provider's console)")
        if not self.reset_tz:
            self.reset_tz = "UTC"
        # validate IANA zone
        try:
            import zoneinfo  # Python 3.9+
            zoneinfo.ZoneInfo(self.reset_tz)
        except Exception as e:
            raise ValueError(f"unknown reset_tz {self.reset_tz!r}") from e
        if self.workers <= 0:
            self.workers = 2
        if self.priority == 0:
            self.priority = 100
        if not self.category:
            self.category = CATEGORY_TEXT
        self.caps = normalize_caps(self.caps)
        if self.caps and not self.caps_source:
            self.caps_source = CAPS_MANUAL
        self.base_url = self.base_url.rstrip("/")

    def to_dict(self, *, include_key: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "model": self.model,
            "priority": self.priority,
            "rpm": self.rpm,
            "rpd": self.rpd,
            "tpm": self.tpm,
            "ash": self.ash,
            "asd": self.asd,
            "workers": self.workers,
            "reset_tz": self.reset_tz,
            "category": self.category or CATEGORY_TEXT,
            "disabled": self.disabled,
        }
        if self.tenant_id:
            out["tenant_id"] = self.tenant_id
        if self.preset:
            out["preset"] = self.preset
        if self.api_key_env and include_key:
            out["api_key_env"] = self.api_key_env
        if self.api_key and include_key:
            out["api_key"] = self.api_key
        if self.json_mode is not None:
            out["json_mode"] = self.json_mode
        if self.system_role is not None:
            out["system_role"] = self.system_role
        if self.caps:
            out["caps"] = list(self.caps)
        if self.caps_source:
            out["caps_source"] = self.caps_source
        return out


@dataclass
class Tenant:
    id: str
    name: str = ""
    tz: str = "UTC"                       # tenant's own day boundary for its daily cap
    daily_request_limit: int = 0          # 0 = unlimited
    # True: the cap counts only requests served by the shared pool; the tenant's own
    # provider keys are never counted (and keep working once the cap is used up).
    pool_only_cap: bool = False
    disabled: bool = False
    # True: do not save this tenant's requests and responses, even when history is on.
    no_history: bool = False
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "tz": self.tz,
            "daily_request_limit": self.daily_request_limit,
            "created_at": _iso(self.created_at),
        }
        if self.pool_only_cap:
            out["pool_only_cap"] = True
        if self.disabled:
            out["disabled"] = True
        if self.no_history:
            out["no_history"] = True
        return out


# ---------------------------------------------------------------------------
# Embeddings, voices, history
# ---------------------------------------------------------------------------


@dataclass
class VoiceSettings:
    """Tunes an ElevenLabs voice for one request. ``None`` keeps the voice's saved value."""

    stability: Optional[float] = None         # 0..1, lower = more expressive
    similarity_boost: Optional[float] = None  # 0..1, higher = closer to the original voice
    style: Optional[float] = None             # 0..1
    speed: Optional[float] = None             # about 0.7..1.2
    use_speaker_boost: Optional[bool] = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "VoiceSettings":
        return cls(**{k: d[k] for k in ("stability", "similarity_boost", "style", "speed", "use_speaker_boost") if k in d})


@dataclass
class EmbedRequest:
    """One embedding vector per input text, from an embedding-capable provider."""

    texts: list[str] = field(default_factory=list)
    tenant_id: str = ""
    provider: str = ""
    max_wait: float = 0.0
    conversation_id: str = ""
    no_history: bool = False
    # Ask for vectors of exactly this size and REJECT (fail over from) any provider that
    # answers with a different size. Set it whenever vectors go into an index.
    dimensions: int = 0


@dataclass
class EmbedResponse:
    vectors: list[list[float]] = field(default_factory=list)
    dimensions: int = 0  # size of every vector; store it with the index
    tokens: int = 0      # estimated input tokens (about 4 characters each)
    provider: str = ""
    model: str = ""      # store this with the index: only compare vectors from the same model
    own: bool = False
    latency_ms: int = 0
    attempts: list[Attempt] = field(default_factory=list)
    id: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "vectors": self.vectors, "dimensions": self.dimensions, "tokens": self.tokens,
            "provider": self.provider, "model": self.model, "latency_ms": self.latency_ms,
        }
        if self.own:
            out["own"] = True
        if self.attempts:
            out["attempts"] = [a.to_dict() for a in self.attempts]
        if self.id:
            out["id"] = self.id
        return out


@dataclass
class Voice:
    """One usable voice (ElevenLabs)."""

    id: str = ""
    name: str = ""
    category: str = ""        # premade | cloned | generated | professional ...
    description: str = ""
    preview_url: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    provider: str = ""        # the provider (and so the account) the voice lives in
    own: bool = False         # lives in the tenant's own ElevenLabs account
    cloned: bool = False      # cloned through airouter by this tenant
    shared: bool = False      # an operator voice shared with every tenant
    requires_verification: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "name": self.name, "provider": self.provider,
                               "own": self.own, "cloned": self.cloned}
        for k in ("category", "description", "preview_url"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.labels:
            out["labels"] = dict(self.labels)
        if self.shared:
            out["shared"] = True
        if self.requires_verification:
            out["requires_verification"] = True
        return out


@dataclass
class VoiceSample:
    filename: str = ""
    data: bytes = b""


@dataclass
class CloneVoiceRequest:
    """Ask for a cloned voice (ElevenLabs Instant Voice Cloning)."""

    name: str = ""
    samples: list[VoiceSample] = field(default_factory=list)  # 1 to 25 clean recordings
    tenant_id: str = ""
    description: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    provider: str = ""
    remove_background_noise: bool = False
    # Must be True: the caller states they have the speaker's permission to clone this voice.
    consent_confirmed: bool = False


@dataclass
class VoiceRecord:
    """Remembers who cloned a voice so tenants never see or use each other's clones."""

    voice_id: str = ""
    tenant_id: str = ""
    provider_id: int = 0
    name: str = ""
    description: str = ""
    created_at: float = field(default_factory=time.time)
    # Only meaningful for the operator (default tenant): a shared voice can be listed and
    # spoken by every tenant. Tenants' own clones are never shared.
    shared: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"voice_id": self.voice_id, "tenant_id": self.tenant_id,
                               "provider_id": self.provider_id, "name": self.name,
                               "created_at": _iso(self.created_at)}
        if self.description:
            out["description"] = self.description
        if self.shared:
            out["shared"] = True
        return out


@dataclass
class HistoryEntry:
    """One saved request and its result. ``created_ns`` is unix nanoseconds (the sort key)."""

    id: str = ""
    tenant_id: str = ""
    created_ns: int = 0
    kind: str = HISTORY_CHAT
    conversation_id: str = ""
    provider: str = ""
    model: str = ""
    own: bool = False
    status: str = "ok"  # ok | error
    error: str = ""
    system: str = ""
    prompt: str = ""    # the last user message
    messages: list[Message] = field(default_factory=list)  # attachments as metadata only
    attachments: list[AttachmentResult] = field(default_factory=list)
    response: str = ""
    tokens: int = 0
    latency_ms: int = 0
    attempts: list[Attempt] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    truncated: bool = False  # prompt or response was cut to the size limit

    @property
    def created_at(self) -> float:
        return self.created_ns / 1e9

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id, "tenant_id": self.tenant_id, "created_at": _iso_ns(self.created_ns),
            "kind": self.kind, "own": self.own, "status": self.status,
        }
        for k in ("conversation_id", "provider", "model", "error", "system", "prompt", "response"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.messages:
            out["messages"] = [m.to_dict() for m in self.messages]
        if self.attachments:
            out["attachments"] = [a.to_dict() for a in self.attachments]
        if self.tokens:
            out["tokens"] = self.tokens
        if self.latency_ms:
            out["latency_ms"] = self.latency_ms
        if self.attempts:
            out["attempts"] = [a.to_dict() for a in self.attempts]
        if self.metadata:
            out["metadata"] = dict(self.metadata)
        if self.truncated:
            out["truncated"] = True
        return out


@dataclass
class HistoryQuery:
    """Filters ``Store.list_history``. Results are newest first."""

    tenant_id: str = ""
    kind: str = ""
    provider: str = ""
    model: str = ""
    conversation_id: str = ""
    status: str = ""
    since_ns: int = 0
    until_ns: int = 0
    search: str = ""   # case-insensitive text in prompt, system or response
    limit: int = 0     # default 50, max 200
    cursor: str = ""   # from the previous page's next cursor


@dataclass
class HistoryDelete:
    """What ``Store.delete_history`` removes. At least one field must be set."""

    ids: list[str] = field(default_factory=list)
    conversation_id: str = ""
    before_ns: int = 0
    all: bool = False


@dataclass
class ConversationSummary:
    conversation_id: str = ""
    entries: int = 0
    first_ns: int = 0
    last_ns: int = 0
    last_provider: str = ""
    last_model: str = ""
    title: str = ""  # the first prompt of the conversation, cut short

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"conversation_id": self.conversation_id, "entries": self.entries,
                               "first_at": _iso_ns(self.first_ns), "last_at": _iso_ns(self.last_ns)}
        for k in ("last_provider", "last_model", "title"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        return out


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _iso_ns(ns: int) -> str:
    """RFC 3339 with microseconds, e.g. 2026-01-02T03:04:05.123456Z."""
    sec, rem = divmod(int(ns), 1_000_000_000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(sec)) + f".{rem // 1000:06d}Z"


def parse_iso(s: str) -> float:
    """Parse a RFC3339-ish timestamp into a unix epoch."""
    s = (s or "").strip()
    if not s:
        return 0.0
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    iso = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), iso)  # nanoseconds to microseconds
    try:
        d = datetime.fromisoformat(iso)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return 0.0


__all__ = [
    "DEFAULT_TENANT_ID",
    "CATEGORY_TEXT",
    "CATEGORY_TTS",
    "CATEGORY_STT",
    "CATEGORY_EMBED",
    "ATTACH_IMAGE", "ATTACH_PDF", "ATTACH_AUDIO", "ATTACH_TEXT",
    "HANDLED_NATIVE", "HANDLED_TEXT", "HANDLED_SKIPPED",
    "ATTACH_MODE_AUTO", "ATTACH_MODE_NATIVE", "ATTACH_MODE_TEXT",
    "CAP_VISION", "CAP_PDF", "CAP_AUDIO",
    "CAPS_MANUAL", "CAPS_DISCOVERED", "CAPS_PRESET", "CAPS_GUESSED",
    "HISTORY_CHAT", "HISTORY_SPEAK", "HISTORY_TRANSCRIBE", "HISTORY_EMBED",
    "ErrConsentRequired", "ErrVoiceCloneNotAllowed", "ErrVoiceNotFound", "NoCapableProviderError",
    "Attachment", "AttachmentResult", "normalize_caps", "VoiceSettings", "EmbedRequest",
    "EmbedResponse", "Voice", "VoiceSample", "CloneVoiceRequest", "VoiceRecord", "HistoryEntry",
    "HistoryQuery", "HistoryDelete", "ConversationSummary",
    "AirouterError",
    "ErrNoProviders",
    "ErrUnknownTenant",
    "ErrTenantDisabled",
    "ErrUnauthorized",
    "ErrBadRequest",
    "ErrTimeout",
    "ErrNotFound",
    "ErrConflict",
    "ContextInfo",
    "ContextSummary",
    "BadRequestError",
    "ExhaustedError",
    "AllFailedError",
    "TenantLimitError",
    "HTTPError",
    "Message",
    "Attempt",
    "Response",
    "Request",
    "SpeakRequest",
    "SpeakResponse",
    "TranscribeRequest",
    "TranscribeResponse",
    "ProviderConfig",
    "Tenant",
    "truncate",
]
