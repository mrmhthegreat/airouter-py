"""Model capabilities: what each model can take (images, PDFs, audio) and how attachments are routed.

A model without capabilities only gets text. Attachments go to models that can take
them; PDFs and documents are read as text for the rest. Capabilities come from (best
first): a person's manual setting, the provider's own API (Ollama, OpenRouter), a
built-in preset (Gemini), or a guess from the model name. A guess that turns out wrong
costs one refused request: the model is then ruled out for six hours.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

import requests

from .attach import AttachItem, AttachSet, ERR_NO_PDF_TEXT, pdf_text_available
from .convert import ffmpeg_available
from .types import (
    ATTACH_AUDIO,
    ATTACH_IMAGE,
    ATTACH_MODE_NATIVE,
    ATTACH_MODE_TEXT,
    ATTACH_PDF,
    ATTACH_TEXT,
    CAP_AUDIO,
    CAP_PDF,
    CAP_VISION,
    CAPS_DISCOVERED,
    CAPS_GUESSED,
    CAPS_MANUAL,
    CAPS_PRESET,
    CATEGORY_TEXT,
    HANDLED_NATIVE,
    HANDLED_TEXT,
    BadRequestError,
    ErrNotFound,
    HTTPError,
    NoCapableProviderError,
    ProviderConfig,
    normalize_caps,
    served_by,
)

if TYPE_CHECKING:  # pragma: no cover
    from ._typing import Router
    from .router_types import Candidate

KIND_UNSUPPORTED_INPUT = "unsupported_input"  # the model refused a kind of file it was sent
LEARN_TTL = 6 * 3600.0
DISCOVER_RETRY = 10 * 60.0


# ---------------------------------------------------------------------------
# effective capabilities
# ---------------------------------------------------------------------------


def is_gemini_provider(p: ProviderConfig) -> bool:
    return served_by(p.base_url, "generativelanguage.googleapis.com")


def preset_caps(p: ProviderConfig) -> Optional[list[str]]:
    """Built-in caps for model families known to take images, PDFs and audio: Gemini chat models."""
    m = p.model.lower()
    if (is_gemini_provider(p) and p.category in ("", CATEGORY_TEXT) and m.startswith("gemini-")
            and "embedding" not in m and "tts" not in m and "transcribe" not in m):
        return [CAP_AUDIO, CAP_PDF, CAP_VISION]
    return None


_VISION_NAME = re.compile(
    r"(^|[-_/:.])(vl([-_/:.]|$)|vision|llava|pixtral|minicpm-v|moondream|internvl|gpt-4o|gpt-4\.1|gpt-4-turbo|"
    r"gpt-5|llama-4|claude-(3|sonnet|opus|haiku))")
_AUDIO_NAME = re.compile(r"(gpt-4o-audio|gpt-audio|voxtral|qwen2-audio|omni)")
_NOT_CHAT = re.compile(r"(embed|tts|whisper|transcribe|speech|guard|moderation|rerank|image-generation|dall-e)")


def guess_caps(model: str, category: str) -> list[str]:
    """Guess from the model name what a chat model takes."""
    m = model.lower()
    if (category and category != CATEGORY_TEXT) or _NOT_CHAT.search(m):
        return []
    out: list[str] = []
    if _AUDIO_NAME.search(m):
        out.append(CAP_AUDIO)
    if _VISION_NAME.search(m) or ("gemma-3" in m and "gemma-3-1b" not in m and "gemma-3:1b" not in m):
        out.append(CAP_VISION)
    return out


def default_caps(base_url: str, model: str, category: str) -> tuple[list[str], str]:
    """What airouter assumes about a model nobody has set up. Source is preset, guessed or ""."""
    p = ProviderConfig(base_url=base_url, model=model, category=category)
    c = preset_caps(p)
    if c:
        return c, CAPS_PRESET
    g = guess_caps(model, category)
    if g:
        return g, CAPS_GUESSED
    return [], ""


def effective_caps(p: ProviderConfig) -> tuple[list[str], str]:
    """What a model can take, and where that came from."""
    if p.caps_source:
        return p.caps, p.caps_source
    return default_caps(p.base_url, p.model, p.category)


# ---------------------------------------------------------------------------
# learned refusals
# ---------------------------------------------------------------------------


class CapState:
    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.no: dict[int, dict[str, float]] = {}   # provider -> capability -> until
        self.tried: dict[int, float] = {}           # provider -> last discovery attempt
        self.disable = False                        # tests


def learn_unsupported(r: "Router", pid: int, caps: list[str], now: float) -> None:
    with r._caps.mu:
        d = r._caps.no.setdefault(pid, {})
        for c in caps:
            d[c] = now + LEARN_TTL


def learned_no(r: "Router", pid: int, cap: str, now: float) -> bool:
    with r._caps.mu:
        until = r._caps.no.get(pid, {}).get(cap)
    return until is not None and now < until


def cap_set(r: "Router", p: ProviderConfig, now: float) -> set[str]:
    """The effective capability set of a model right now: declared, minus anything it recently refused."""
    caps, _ = effective_caps(p)
    return {c for c in caps if not learned_no(r, p.id, c, now)}


_REFUSAL_TOPIC = ("multimodal", "modalit", "vision", "text-only", "text only", "image input", "image_url",
                  "input_audio", "audio input", "file input")
_REFUSAL_NEG = ("not", "unsupported", "only", "cannot", "can't", "invalid", "must")


def attachment_refusal(err: BaseException) -> bool:
    """Recognise an upstream error meaning "this model cannot take that kind of input", as opposed
    to any other 400 (a bad temperature, a corrupt image, a too long prompt). It needs BOTH a word
    about the kind of input and a word about not supporting it, or an explicit multimodal message."""
    if not isinstance(err, HTTPError) or err.code not in (400, 415, 422):
        return False
    b = (err.body or "").lower()
    has = lambda *ws: any(w in b for w in ws)  # noqa: E731
    if has(*_REFUSAL_TOPIC):
        return has(*_REFUSAL_NEG)
    return has("image", "audio", "pdf", "file") and has(
        "not support", "unsupported", "doesn't support", "does not support", "not allowed", "cannot process")


# ---------------------------------------------------------------------------
# the plan: what happens to each attachment on one model
# ---------------------------------------------------------------------------


@dataclass
class ItemPlan:
    it: AttachItem
    handling: str  # HANDLED_NATIVE | HANDLED_TEXT


def cap_for(kind: str) -> str:
    return {ATTACH_IMAGE: CAP_VISION, ATTACH_AUDIO: CAP_AUDIO, ATTACH_PDF: CAP_PDF}.get(kind, "")


def native_audio_format(mime: str) -> bool:
    return mime in ("audio/wav", "audio/mpeg")


def plan_for(r: "Router", p: ProviderConfig, s: AttachSet, mode: str, now: float
             ) -> tuple[list[ItemPlan], int, str, bool]:
    """For one model, decide how each attachment would be handled.

    Returns ``(plans, text_pdfs, reason, ok)``; ``ok`` is False (with a reason) when the model
    cannot take the request.
    """
    caps = cap_set(r, p, now)
    ollama = p.kind == "ollama"
    plans: list[ItemPlan] = []
    text_pdfs = 0
    for it in s.items:
        if it.kind == ATTACH_TEXT:
            plans.append(ItemPlan(it, HANDLED_TEXT))
        elif it.kind == ATTACH_IMAGE:
            if CAP_VISION not in caps:
                return [], 0, "no vision capability", False
            plans.append(ItemPlan(it, HANDLED_NATIVE))
        elif it.kind == ATTACH_AUDIO:
            if ollama or CAP_AUDIO not in caps:
                return [], 0, "no audio capability", False
            if not native_audio_format(it.mime) and not ffmpeg_available():
                return [], 0, f"audio must be wav or mp3 (ffmpeg is needed to convert {it.mime})", False
            plans.append(ItemPlan(it, HANDLED_NATIVE))
        elif it.kind == ATTACH_PDF:
            native = (not ollama) and CAP_PDF in caps
            if mode == ATTACH_MODE_NATIVE:
                if not native:
                    return [], 0, "no pdf capability (attach mode native)", False
                plans.append(ItemPlan(it, HANDLED_NATIVE))
            elif mode == ATTACH_MODE_TEXT:
                if not pdf_text_available():
                    return [], 0, ERR_NO_PDF_TEXT, False
                plans.append(ItemPlan(it, HANDLED_TEXT))
                text_pdfs += 1
            elif native:
                plans.append(ItemPlan(it, HANDLED_NATIVE))
            elif pdf_text_available():
                plans.append(ItemPlan(it, HANDLED_TEXT))
                text_pdfs += 1
            else:
                return [], 0, "no pdf capability and " + ERR_NO_PDF_TEXT, False
    return plans, text_pdfs, "", True


def filter_by_attachments(r: "Router", cands: "list[Candidate]", s: AttachSet, mode: str, now: float
                          ) -> "list[Candidate]":
    """Keep the models that can take the request; put the ones that take every file natively
    before the ones that must read PDFs as text."""
    keep: list[tuple[Candidate, int]] = []
    reasons: dict[str, str] = {}
    for c in cands:
        auto_discover(r, c)
        _plans, text, why, ok = plan_for(r, c.cfg, s, mode, now)
        if ok:
            keep.append((c, text))
        else:
            reasons[c.cfg.name] = why
    if not keep:
        needs: set[str] = set()
        for it in s.items:
            if it.kind in (ATTACH_IMAGE, ATTACH_AUDIO):
                needs.add(cap_for(it.kind))
            elif it.kind == ATTACH_PDF and (mode == ATTACH_MODE_NATIVE or not pdf_text_available()):
                needs.add(CAP_PDF)
        raise NoCapableProviderError(sorted(needs) or ["attachments"], reasons)
    keep.sort(key=lambda kv: kv[1])  # stable: fewer text-converted PDFs first
    return [c for c, _ in keep]


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def discover_caps(r: "Router", p: ProviderConfig) -> tuple[list[str], bool]:
    """Ask the provider's own API what the model can take. ``ok`` is False when the provider
    cannot tell (unknown model, old server, no such API). Raises on network/HTTP errors."""
    if p.kind == "ollama":
        resp = r.session.post(p.base_url + "/api/show", json={"model": p.model}, timeout=6)
        if resp.status_code // 100 != 2:
            raise RuntimeError(f"HTTP {resp.status_code}")
        try:
            caps = resp.json().get("capabilities")
        except ValueError:
            return [], False
        if caps is None:
            return [], False  # an older Ollama does not report capabilities
        return ([CAP_VISION] if "vision" in caps else []), True
    if served_by(p.base_url, "openrouter.ai"):
        headers = {"Authorization": f"Bearer {p.resolve_key()}"} if p.resolve_key() else {}
        resp = r.session.get(p.base_url.rstrip("/") + "/models", headers=headers, timeout=6)
        if resp.status_code // 100 != 2:
            raise RuntimeError(f"HTTP {resp.status_code}")
        for m in resp.json().get("data", []):
            if m.get("id") != p.model:
                continue
            out: list[str] = []
            for i in (m.get("architecture") or {}).get("input_modalities") or []:
                if i == "image":
                    out.append(CAP_VISION)
                elif i == "audio":
                    out.append(CAP_AUDIO)
                elif i == "file":
                    out.append(CAP_PDF)
            return sorted(out), True
        return [], False  # model id not in the list
    return [], False


def auto_discover(r: "Router", c: "Candidate") -> None:
    """Fill in a model's capabilities the first time they are needed, for providers that can
    report them (Ollama, OpenRouter) and that nobody set by hand. Saved once; failures are retried later."""
    p = c.cfg
    if p.caps_source or r._caps.disable or p.id == 0 or preset_caps(p):
        return
    if p.kind != "ollama" and not served_by(p.base_url, "openrouter.ai"):
        return
    now = r.now()
    with r._caps.mu:
        last = r._caps.tried.get(p.id)
        if last is not None and now - last < DISCOVER_RETRY:
            return
        r._caps.tried[p.id] = now
    try:
        caps, ok = discover_caps(r, p)
    except (requests.RequestException, RuntimeError, ValueError):
        return
    if not ok:
        return
    try:
        r.store.set_provider_caps(p.id, caps, CAPS_DISCOVERED)
    except Exception:  # noqa: BLE001
        return
    c.cfg.caps, c.cfg.caps_source = caps, CAPS_DISCOVERED
    r.refresh_providers()  # later requests must see it now, not after the next periodic refresh


# ---------------------------------------------------------------------------
# public API (exposed as Router methods)
# ---------------------------------------------------------------------------


def _provider_by_id(r: "Router", id: int) -> ProviderConfig:
    for p in r.store.list_providers():
        if p.id == id:
            return p
    raise ErrNotFound()


def set_provider_caps(r: "Router", id: int, caps: list[str]) -> None:
    """Set a model's capabilities by hand ("manual": never overwritten by discovery).
    Pass an empty list to say "text only"."""
    try:
        norm = normalize_caps(caps)
    except ValueError as e:
        raise BadRequestError(str(e)) from e
    r.store.set_provider_caps(id, norm, CAPS_MANUAL)
    r.refresh_providers()


def reset_provider_caps(r: "Router", id: int) -> None:
    """Go back to automatic capabilities (built-in guess or discovery)."""
    r.store.set_provider_caps(id, [], "")
    with r._caps.mu:
        r._caps.tried.pop(id, None)
        r._caps.no.pop(id, None)
    r.refresh_providers()


def discover_provider_caps(r: "Router", id: int, force: bool = False) -> tuple[list[str], str]:
    """Ask the provider what the model can take and save it. A manual setting is kept unless
    ``force``. Returns ``(caps, source)`` now in effect."""
    p = _provider_by_id(r, id)
    if p.caps_source == CAPS_MANUAL and not force:
        return p.caps, p.caps_source
    try:
        caps, ok = discover_caps(r, p)
    except (requests.RequestException, RuntimeError, ValueError) as e:
        raise BadRequestError(f"discovery failed: {e}") from e
    if not ok:
        c, src = default_caps(p.base_url, p.model, p.category)
        if c:
            return c, src  # not saved: it is only what airouter assumes
        raise BadRequestError(
            "this provider cannot report model capabilities (only Ollama and OpenRouter can) and the model "
            f"name gives no hint; set them with: provider caps {id} vision,pdf")
    r.store.set_provider_caps(id, caps, CAPS_DISCOVERED)
    r.refresh_providers()
    return caps, CAPS_DISCOVERED
