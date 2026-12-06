"""A small ElevenLabs API client: text to speech, voices, voice cloning and speech to text.

Python port of ``pkg/elevenlabs``. Standalone on purpose: it knows nothing about the router, so it
can be used alone and tested against a mock server. The router (:mod:`airouter.speak`,
:mod:`airouter.voices`) builds on it.

ElevenLabs does not follow the OpenAI audio API: its own endpoints, an ``xi-api-key`` header instead
of ``Authorization: Bearer``, voices addressed by id, and a different body for text to speech.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import quote, urlencode

import requests

DEFAULT_BASE_URL = "https://api.elevenlabs.io"


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "…"


class APIError(Exception):
    """An ElevenLabs HTTP error with the status and body kept, so the router can classify it
    (401 -> key problem, 429 -> rate limit, 5xx -> outage) the way it does for other providers."""

    def __init__(self, status: int, body: str, retry_after: float = 0.0) -> None:
        super().__init__(f"elevenlabs: HTTP {status}: {_truncate(body, 300)}")
        self.status = status
        self.body = body
        self.retry_after = retry_after

    def is_voice_not_found(self) -> bool:
        """True for a 404 that names a voice (as opposed to a wrong URL)."""
        return self.status == 404 and "voice" in self.body.lower()


@dataclass
class VoiceSettings:
    """Tunes a voice for one request. ``None`` means "keep the voice's saved value"."""

    stability: Optional[float] = None
    similarity_boost: Optional[float] = None
    style: Optional[float] = None
    speed: Optional[float] = None
    use_speaker_boost: Optional[bool] = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class SpeakOptions:
    voice_id: str = ""            # required
    text: str = ""                # required
    model_id: str = ""            # e.g. eleven_multilingual_v2 (API default), eleven_flash_v2_5
    output_format: str = ""       # codec_rate_bitrate, e.g. mp3_44100_128, opus_48000_64, wav_24000, pcm_24000
    language_code: str = ""       # ISO 639-1, optional
    settings: Optional[VoiceSettings] = None


@dataclass
class Voice:
    voice_id: str = ""
    name: str = ""
    category: str = ""            # premade | cloned | generated | professional ...
    description: str = ""
    preview_url: str = ""
    labels: dict[str, str] = field(default_factory=dict)


@dataclass
class Sample:
    filename: str = ""
    data: bytes = b""


@dataclass
class CloneOptions:
    name: str = ""
    description: str = ""
    samples: list[Sample] = field(default_factory=list)  # 1..25 recordings
    labels: dict[str, str] = field(default_factory=dict)
    remove_background_noise: bool = False


@dataclass
class CloneResult:
    voice_id: str = ""
    requires_verification: bool = False


class Client:
    """Talks to ElevenLabs. ``base_url`` has no trailing slash and no /v1 (default
    https://api.elevenlabs.io); ``api_key`` is sent as the ``xi-api-key`` header."""

    def __init__(self, api_key: str, base_url: str = "", session: Optional[requests.Session] = None,
                 timeout: float = 90.0) -> None:
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.session = session or requests.Session()
        self.timeout = timeout

    def _do(self, method: str, path: str, *, data: Any = None, json_body: Any = None,
            files: Any = None, limit: int = 8 << 20) -> tuple[bytes, requests.structures.CaseInsensitiveDict]:
        headers = {"xi-api-key": self.api_key}
        resp = self.session.request(method, self.base_url + path, headers=headers, data=data, json=json_body,
                                    files=files, timeout=self.timeout)
        body = resp.content[:limit]
        if resp.status_code // 100 != 2:
            try:
                ra = float(resp.headers.get("Retry-After", "") or 0)
            except ValueError:
                ra = 0.0
            raise APIError(resp.status_code, body.decode("utf-8", "replace"), ra)
        return body, resp.headers

    def speak(self, o: SpeakOptions) -> tuple[bytes, str]:
        """Turn text into audio. Returns ``(audio, content_type)``. The audio format comes from
        ``o.output_format`` (default mp3_44100_128)."""
        if not o.voice_id or not o.text.strip():
            raise ValueError("elevenlabs: voice_id and text are required")
        body: dict[str, Any] = {"text": o.text}
        if o.model_id:
            body["model_id"] = o.model_id
        if o.language_code:
            body["language_code"] = o.language_code
        if o.settings is not None:
            body["voice_settings"] = o.settings.to_dict()
        path = "/v1/text-to-speech/" + quote(o.voice_id, safe="")
        if o.output_format:
            path += "?output_format=" + quote(o.output_format, safe="")
        data, hdr = self._do("POST", path, json_body=body, limit=32 << 20)
        return data, hdr.get("Content-Type", "")

    def voices(self, search: str = "") -> list[Voice]:
        """Every voice the key can use (premade, cloned and shared ones), following pagination."""
        out: list[Voice] = []
        token = ""
        for _ in range(20):  # hard stop, in case the API loops
            q = {"page_size": "100"}
            if search:
                q["search"] = search
            if token:
                q["next_page_token"] = token
            data, _ = self._do("GET", "/v2/voices?" + urlencode(q))
            try:
                d = json.loads(data)
            except ValueError as e:
                raise ValueError(f"elevenlabs: bad voices response: {e}") from e
            for v in d.get("voices") or []:
                out.append(Voice(voice_id=v.get("voice_id", ""), name=v.get("name", ""),
                                 category=v.get("category", "") or "", description=v.get("description", "") or "",
                                 preview_url=v.get("preview_url", "") or "", labels=v.get("labels") or {}))
            if not d.get("has_more") or not d.get("next_page_token"):
                break
            token = d["next_page_token"]
        return out

    def clone_voice(self, o: CloneOptions) -> CloneResult:
        """Instant Voice Cloning: makes a new voice from 1 to 25 recordings of one speaker.
        The caller is responsible for the speaker's consent."""
        if not o.name.strip() or not o.samples:
            raise ValueError("elevenlabs: name and at least one sample are required")
        form: dict[str, str] = {"name": o.name}
        if o.description:
            form["description"] = o.description
        if o.remove_background_noise:
            form["remove_background_noise"] = "true"
        if o.labels:
            form["labels"] = json.dumps(o.labels)
        files = [("files", (s.filename or f"sample{i + 1}.mp3", s.data, "application/octet-stream"))
                 for i, s in enumerate(o.samples)]
        data, _ = self._do("POST", "/v1/voices/add", data=form, files=files, limit=1 << 20)
        try:
            d = json.loads(data)
        except ValueError:
            d = {}
        if not d.get("voice_id"):
            raise ValueError("elevenlabs: bad clone response: " + _truncate(data.decode("utf-8", "replace"), 200))
        return CloneResult(voice_id=d["voice_id"], requires_verification=bool(d.get("requires_verification")))

    def delete_voice(self, voice_id: str) -> None:
        """Remove a voice from the account (cloned voices only)."""
        self._do("DELETE", "/v1/voices/" + quote(voice_id, safe=""), limit=1 << 20)

    def transcribe(self, audio: bytes, filename: str = "", mime_type: str = "", model_id: str = "",
                   language_code: str = "") -> tuple[str, str]:
        """Speech to text. Returns ``(text, language_code)``. The model defaults to scribe_v1."""
        form = {"model_id": model_id or "scribe_v1"}
        if language_code:
            form["language_code"] = language_code
        files = {"file": (filename or "audio.bin", audio, mime_type or "application/octet-stream")}
        data, _ = self._do("POST", "/v1/speech-to-text", data=form, files=files)
        try:
            d = json.loads(data)
        except ValueError as e:
            raise ValueError(f"elevenlabs: bad transcription response: {e}") from e
        return d.get("text", ""), d.get("language_code", "") or ""


_ = uuid  # (kept for parity: Go builds its own multipart boundary)

__all__ = ["Client", "APIError", "VoiceSettings", "SpeakOptions", "Voice", "Sample", "CloneOptions",
           "CloneResult", "DEFAULT_BASE_URL"]
