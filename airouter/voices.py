"""ElevenLabs in the router: voice resolution, per-tenant voice privacy, cloning, and TTS/STT calls.

Python port of ``pkg/router/elevenlabs.go`` and ``pkg/router/voices.go``.

ElevenLabs is detected from the provider's base URL (``elevenlabs.io``), like Gemini, so no new
provider "kind" is needed. Its voices live in an ElevenLabs *account* (one per provider/API key).
Voices a tenant cloned are private to that tenant: other tenants neither see nor speak them.
"""
from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Optional

from . import elevenlabs as el
from .types import (
    DEFAULT_TENANT_ID,
    BadRequestError,
    CloneVoiceRequest,
    ErrConsentRequired,
    ErrTenantDisabled,
    ErrUnknownTenant,
    ErrVoiceCloneNotAllowed,
    ErrVoiceNotFound,
    HTTPError,
    ProviderConfig,
    SpeakRequest,
    TranscribeRequest,
    Voice,
    VoiceRecord,
    truncate,
)

if TYPE_CHECKING:  # pragma: no cover
    from .router import Candidate, Router

VOICE_CACHE_TTL = 300.0
MAX_VOICE_SAMPLES = 25
MAX_VOICE_SAMPLE_BYTES = 12 << 20
MAX_VOICE_TOTAL_BYTES = 50 << 20
VOICE_ID_RE = re.compile(r"^[A-Za-z0-9]{20}$")


def is_elevenlabs(p: ProviderConfig) -> bool:
    return "elevenlabs.io" in p.base_url


class VoiceNotFoundError(ErrVoiceNotFound):
    """"This voice does not exist for this tenant in this account." Not the provider's fault,
    so it never pauses the provider."""

    def __init__(self, voice: str = "") -> None:
        super().__init__()
        self.voice = voice
        self.args = (f'voice {voice!r} not found for this provider (use GET /v1/voices to list voices)',)

    def __str__(self) -> str:
        return self.args[0]


def el_client(r: "Router", p: ProviderConfig) -> el.Client:
    return el.Client(api_key=p.resolve_key(), base_url=p.base_url, session=r.session)


def el_err(err: Exception, voice: str) -> Exception:
    """Convert an ElevenLabs API error into the error types the router's classifier understands."""
    if isinstance(err, el.APIError):
        if err.is_voice_not_found():
            return VoiceNotFoundError(voice)
        return HTTPError(code=err.status, body=err.body, retry_after=err.retry_after)
    return err


class VoiceCache:
    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.m: dict[int, tuple[float, list[el.Voice]]] = {}

    def get(self, id: int, now: float) -> Optional[list[el.Voice]]:
        with self.mu:
            e = self.m.get(id)
            if e is None or now - e[0] > VOICE_CACHE_TTL:
                return None
            return e[1]

    def put(self, id: int, now: float, v: list[el.Voice]) -> None:
        with self.mu:
            self.m[id] = (now, v)

    def drop(self, id: int) -> None:
        with self.mu:
            self.m.pop(id, None)


def account_voices(r: "Router", p: ProviderConfig) -> list[el.Voice]:
    """Every voice in the provider's ElevenLabs account (cached 5 min)."""
    v = r._vcache.get(p.id, r.now())
    if v is not None:
        return v
    try:
        v = el_client(r, p).voices("")
    except Exception as e:  # noqa: BLE001
        raise el_err(e, "") from e
    r._vcache.put(p.id, r.now(), v)
    return v


def shared_rec(rec: Optional[VoiceRecord]) -> bool:
    """An operator voice the operator chose to share: every tenant that can use the provider may
    list and speak it. Everything else stays private to the tenant that cloned it."""
    return rec is not None and rec.tenant_id == DEFAULT_TENANT_ID and rec.shared


def visible_voices(r: "Router", p: ProviderConfig, tenant_id: str) -> list[el.Voice]:
    """The account's voices minus every voice another tenant cloned (shared operator clones stay visible)."""
    allv = account_voices(r, p)
    hidden = {rec.voice_id for rec in r.store.list_voices("") if rec.tenant_id != tenant_id and not shared_rec(rec)}
    return [v for v in allv if v.voice_id not in hidden]


def resolve_voice(r: "Router", p: ProviderConfig, tenant_id: str, voice: str) -> tuple[str, str]:
    """Turn what the caller wrote (empty, a voice id, or a voice name) into ``(voice_id, name)``
    this tenant may use on this provider."""
    voice = (voice or "").strip()
    if VOICE_ID_RE.match(voice):
        rec = r.store.voice_by_id(voice)
        if rec is not None and ((rec.tenant_id != tenant_id and not shared_rec(rec)) or rec.provider_id != p.id):
            raise VoiceNotFoundError(voice)  # somebody else's clone
        return voice, voice
    vs = visible_voices(r, p, tenant_id)
    if voice == "":  # default: the first ready-made voice, else the first voice
        for v in vs:
            if v.category == "premade":
                return v.voice_id, v.name
        if vs:
            return vs[0].voice_id, vs[0].name
        raise VoiceNotFoundError("(default: this account has no voices)")
    want = voice.lower()
    contains = []
    for v in vs:
        n = v.name.lower()
        if n == want:
            return v.voice_id, v.name
        if want in n:
            contains.append(v)
    if len(contains) == 1:  # "rachel" finds "Rachel - Calm", but only when it is unambiguous
        return contains[0].voice_id, contains[0].name
    raise VoiceNotFoundError(voice)


def pin_clone_provider(r: "Router", tenant_id: str, voice: str) -> Optional[int]:
    """When the voice is one of this tenant's own clones, only the provider (account) that holds it
    can speak it, so failover must not wander."""
    voice = (voice or "").strip()
    if not voice:
        return None
    rec = r.store.voice_by_id(voice)
    if rec is not None:
        return rec.provider_id if (rec.tenant_id == tenant_id or shared_rec(rec)) else None
    for rec in r.store.list_voices(tenant_id):  # the tenant's own clones first
        if rec.name.lower() == voice.lower():
            return rec.provider_id
    for rec in r.store.list_voices(""):  # then the operator's shared voices, by name
        if shared_rec(rec) and rec.name.lower() == voice.lower():
            return rec.provider_id
    return None


def voice_candidates(r: "Router", req: SpeakRequest, cands: "list[Candidate]") -> "list[Candidate]":
    """Narrow the TTS candidates to the providers that can really speak ``req.voice``, BEFORE any
    request is sent, so a provider with a better priority (Groq, Gemini) is never asked for an
    ElevenLabs voice, answers HTTP 400, and gets paused for everybody.

    Other voices ("tara", "Kore", empty) are left alone.
    """
    voice = (req.voice or "").strip()
    if not voice:
        return cands
    pid = pin_clone_provider(r, req.tenant_id, voice)
    if pid is not None:
        pinned = [c for c in cands if c.cfg.id == pid]
        if not pinned:
            raise ErrVoiceNotFound()
        return pinned
    els = [c for c in cands if is_elevenlabs(c.cfg)]
    if not els or len(els) == len(cands):
        return cands
    if VOICE_ID_RE.match(voice):
        return els
    for c in els:
        try:
            resolve_voice(r, c.cfg, req.tenant_id, voice)
            return els
        except Exception:  # noqa: BLE001
            continue
    return cands


def el_format(fmt: str) -> tuple[str, str, str]:
    """Map airouter's audio format names to ``(elevenlabs_output_format, content_type, actual)``.
    WAV is built from 24 kHz PCM (works on every plan); mp3/opus are native, so no ffmpeg is needed."""
    f = (fmt or "").lower()
    if f == "mp3":
        return "mp3_44100_128", "audio/mpeg", "mp3"
    if f in ("opus", "ogg"):
        return "opus_48000_64", "audio/ogg", "opus"
    if f == "pcm":
        return "pcm_24000", "audio/L16;codec=pcm;rate=24000", "pcm"
    return "pcm_24000", "audio/wav", "wav"  # "", "wav" and anything ElevenLabs cannot make


def call_speak_elevenlabs(r: "Router", p: ProviderConfig, req: SpeakRequest, fmt: str):
    """Returns ``(audio, content_type, out_format, voice, error)`` like the other TTS callers."""
    from .convert import pcm_to_wav
    try:
        vid, name = resolve_voice(r, p, req.tenant_id, req.voice)
    except Exception as e:  # noqa: BLE001
        return b"", "", "", req.voice, e
    name = name or vid
    of, ct, actual = el_format(fmt)
    model = (req.model or "").strip() or p.model
    vs = None
    if req.voice_settings is not None:
        s = req.voice_settings
        vs = el.VoiceSettings(s.stability, s.similarity_boost, s.style, s.speed, s.use_speaker_boost)
    try:
        data, got_ct = el_client(r, p).speak(el.SpeakOptions(
            voice_id=vid, text=req.text, model_id=model, output_format=of, language_code=req.language, settings=vs))
    except Exception as e:  # noqa: BLE001
        return b"", "", "", name, el_err(e, name)
    if actual == "wav":
        data = pcm_to_wav(data, 24000, 1, 16)
    elif actual == "opus" and data[:4] != b"OggS":
        ct = got_ct  # not an Ogg file: report what the server said
    return data, ct, actual, name, None


def call_transcribe_elevenlabs(r: "Router", p: ProviderConfig, req: TranscribeRequest) -> tuple[str, str]:
    from .transcribe import _mime_from_filename
    mime = req.mime_type or _mime_from_filename(req.filename)
    try:
        return el_client(r, p).transcribe(req.audio, req.filename, mime, p.model, req.language)
    except Exception as e:  # noqa: BLE001
        raise el_err(e, "") from e


# ---------------------------------------------------------------------------
# listing, cloning, deleting, sharing
# ---------------------------------------------------------------------------


def el_providers(r: "Router", tenant_id: str, name: str = "", own_only: bool = False) -> "list[Candidate]":
    out = []
    for c in r._snapshot():
        if not is_elevenlabs(c.cfg) or c.cfg.disabled or not c.cfg.has_key():
            continue
        if c.cfg.tenant_id and c.cfg.tenant_id != tenant_id:
            continue
        if own_only and not c.cfg.tenant_id:
            continue
        if name and c.cfg.name != name:
            continue
        out.append(c)
    out.sort(key=lambda c: (not c.cfg.tenant_id, c.cfg.priority, c.cfg.id))  # own keys first
    return out


def active_tenant(r: "Router", id: str):
    t = r.store.tenant_by_id(id or DEFAULT_TENANT_ID)
    if t is None:
        raise ErrUnknownTenant()
    if t.disabled:
        raise ErrTenantDisabled()
    return t


def voice_matches(v: el.Voice, q: str) -> bool:
    if q in f"{v.name} {v.description} {v.category}".lower():
        return True
    return any(q in f"{k} {val}".lower() for k, val in v.labels.items())


def list_voices(r: "Router", tenant_id: str = "", provider: str = "", search: str = "") -> list[Voice]:
    """Every voice this tenant can speak: premade and shared voices of the ElevenLabs accounts it
    can use, plus its own clones. Voices cloned by other tenants are never listed."""
    t = active_tenant(r, tenant_id)
    provs = el_providers(r, t.id, provider)
    if not provs:
        raise RuntimeError("airouter: no ElevenLabs provider configured "
                           "(provider add -preset elevenlabs -model eleven_multilingual_v2 -category tts)")
    recs = r.store.list_voices("")
    mine = {x.voice_id for x in recs if x.tenant_id == t.id}
    shared = {x.voice_id for x in recs if shared_rec(x)}
    q = (search or "").strip().lower()
    seen: set[str] = set()
    out: list[Voice] = []
    last_err: Optional[Exception] = None
    ok = 0
    for c in provs:
        try:
            vs = visible_voices(r, c.cfg, t.id)
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        ok += 1
        for v in vs:
            if v.voice_id in seen or (q and not voice_matches(v, q)):
                continue
            seen.add(v.voice_id)
            out.append(Voice(id=v.voice_id, name=v.name, category=v.category, description=v.description,
                             preview_url=v.preview_url, labels=v.labels, provider=c.cfg.name,
                             own=bool(c.cfg.tenant_id), cloned=v.voice_id in mine, shared=v.voice_id in shared))
    if ok == 0 and last_err is not None:
        raise last_err
    return out


def clone_voice(r: "Router", req: CloneVoiceRequest) -> Voice:
    """Instant Voice Cloning. The caller must confirm they have the speaker's permission.

    A tenant clones with its OWN ElevenLabs key unless the operator allows cloning in the shared
    account (``TenantPolicy.allow_shared_voice_clone``); the default tenant always may.
    """
    t = active_tenant(r, req.tenant_id)
    if not req.consent_confirmed:
        raise ErrConsentRequired()
    name = (req.name or "").strip()
    if not name or len(name) > 100:
        raise BadRequestError("voice name is required (max 100 characters)")
    if not req.samples or len(req.samples) > MAX_VOICE_SAMPLES:
        raise BadRequestError(f"send 1 to {MAX_VOICE_SAMPLES} audio samples")
    total = 0
    for s in req.samples:
        if not s.data:
            raise BadRequestError(f"sample {s.filename!r} is empty")
        if len(s.data) > MAX_VOICE_SAMPLE_BYTES:
            raise BadRequestError(f"sample {s.filename!r} is larger than {MAX_VOICE_SAMPLE_BYTES >> 20} MB")
        total += len(s.data)
    if total > MAX_VOICE_TOTAL_BYTES:
        raise BadRequestError(f"samples are larger than {MAX_VOICE_TOTAL_BYTES >> 20} MB in total")
    max_voices = r.tpolicy.max_cloned_voices if r.tpolicy.max_cloned_voices > 0 else 10
    if len(r.store.list_voices(t.id)) >= max_voices:
        raise BadRequestError(f"at most {max_voices} cloned voices per tenant (delete one first)")
    own_only = t.id != DEFAULT_TENANT_ID and not r.tpolicy.allow_shared_voice_clone
    provs = el_providers(r, t.id, req.provider, own_only)
    if not provs:
        if own_only:
            raise ErrVoiceCloneNotAllowed()
        raise RuntimeError("airouter: no ElevenLabs provider configured")
    c = provs[0]
    try:
        res = el_client(r, c.cfg).clone_voice(el.CloneOptions(
            name=name, description=req.description, samples=[el.Sample(s.filename, s.data) for s in req.samples],
            labels=req.labels, remove_background_noise=req.remove_background_noise))
    except el.APIError as e:
        if e.status in (400, 402, 403, 422):
            raise BadRequestError(f"ElevenLabs refused the clone (HTTP {e.status}): {truncate(e.body, 300)}") from e
        raise el_err(e, name) from e
    r.store.save_voice(VoiceRecord(voice_id=res.voice_id, tenant_id=t.id, provider_id=c.cfg.id, name=name,
                                   description=req.description, created_at=r.now()))
    r._vcache.drop(c.cfg.id)
    return Voice(id=res.voice_id, name=name, category="cloned", description=req.description, labels=req.labels,
                 provider=c.cfg.name, own=bool(c.cfg.tenant_id), cloned=True,
                 requires_verification=res.requires_verification)


def delete_voice(r: "Router", tenant_id: str, voice_id: str) -> None:
    """Remove a voice the tenant cloned (from ElevenLabs and from airouter). Another tenant's voice
    reports as not found."""
    t = active_tenant(r, tenant_id)
    rec = r.store.voice_by_id((voice_id or "").strip())
    if rec is None or rec.tenant_id != t.id:
        raise ErrVoiceNotFound()
    for c in r._snapshot():
        if c.cfg.id != rec.provider_id:
            continue
        try:
            el_client(r, c.cfg).delete_voice(rec.voice_id)
        except el.APIError as e:
            if e.status != 404:  # 404 = already gone
                raise el_err(e, rec.name) from e
        r._vcache.drop(c.cfg.id)
        break
    r.store.delete_voice(rec.voice_id)


def share_voice(r: "Router", tenant_id: str, voice_id: str, shared: bool) -> None:
    """Let every tenant list and speak one of the operator's own cloned voices (or take that back).
    Only the default tenant's clones can be shared."""
    t = active_tenant(r, tenant_id)
    rec = r.store.voice_by_id((voice_id or "").strip())
    if rec is None or rec.tenant_id != t.id:
        raise ErrVoiceNotFound()
    if rec.tenant_id != DEFAULT_TENANT_ID:
        raise BadRequestError("only the operator can share a voice")
    r.store.set_voice_shared(rec.voice_id, shared)
