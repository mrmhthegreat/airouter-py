"""Audio conversion helpers (ffmpeg) and PCM -> WAV.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess
import threading
from typing import Optional

from .types import AirouterError


class ErrNoConverter(AirouterError):
    """Audio conversion is wanted but ffmpeg is not installed.

    ``speak`` then returns the provider's original format (and says so in
    ``SpeakResponse.format``) instead of failing the request.
    """

    def __init__(self) -> None:
        super().__init__("airouter: ffmpeg not found, cannot convert audio")


def ffmpeg_path() -> Optional[str]:
    return shutil.which("ffmpeg")


def ffmpeg_available() -> bool:
    return ffmpeg_path() is not None


# Limits how many ffmpeg processes run at once, so a burst of requests cannot use up
# all the CPU or memory of the machine.
_slots = threading.BoundedSemaphore(4)


def convert_audio(data: bytes, to: str, timeout: float = 20.0) -> tuple[bytes, str]:
    """Convert audio bytes to ``mp3`` or ``opus`` (an Ogg/Opus file, the format WhatsApp voice
    notes use). Needs ffmpeg on the PATH. Returns ``(audio, content_type)``."""
    bin_ = ffmpeg_path()
    if not bin_:
        raise ErrNoConverter()
    to = (to or "").lower()
    if to == "mp3":
        args, ct = ["-f", "mp3", "-codec:a", "libmp3lame", "-q:a", "4"], "audio/mpeg"
    elif to in ("opus", "ogg"):
        # Mono Ogg/Opus: what WhatsApp and Telegram voice notes expect.
        args, ct = ["-f", "ogg", "-codec:a", "libopus", "-b:a", "32k", "-ac", "1", "-application", "voip"], "audio/ogg"
    else:
        raise AirouterError(f"airouter: cannot convert to {to!r} (use mp3 or opus)")
    with _slots:
        try:
            p = subprocess.run(  # noqa: S603 - fixed args, binary from shutil.which
                [bin_, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", *args, "pipe:1"],
                input=data, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as e:
            raise AirouterError("airouter: ffmpeg timed out") from e
    if p.returncode != 0:
        raise AirouterError(f"airouter: ffmpeg failed: {p.stderr.decode('utf-8', 'replace').strip()}")
    if not p.stdout:
        raise AirouterError("airouter: ffmpeg produced no audio")
    return p.stdout, ct


def maybe_convert(audio: bytes, content_type: str, have: str, want: str) -> tuple[bytes, str, str]:
    """Convert to the format the caller asked for when it differs. On any failure keep the
    original audio, so a missing converter never turns a good synthesis into an error."""
    want = (want or "").strip().lower()
    if not want or want == (have or "").lower() or (want == "ogg" and have == "opus"):
        return audio, content_type, have
    if want not in ("mp3", "opus", "ogg"):
        return audio, content_type, have
    try:
        out, ct = convert_audio(audio, want)
    except AirouterError:
        return audio, content_type, have
    return out, ct, "opus" if want == "ogg" else want


def has_audio_header(b: bytes) -> bool:
    """True when ``b`` starts with a known audio container signature."""
    if b[:4] in (b"RIFF", b"OggS", b"fLaC") or b[:3] == b"ID3":
        return True
    return len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0  # MPEG frame sync


_RATE_RE = re.compile(r"rate=(\d+)")


def ensure_wav(b: bytes, content_type: str) -> tuple[bytes, str]:
    """Turn raw 16-bit mono PCM into a WAV file.

    Gemini TTS answers with raw PCM (mime ``audio/L16;codec=pcm;rate=24000``) and no header,
    which players and ffmpeg cannot open. Anything that already has a header is returned as is.
    """
    ct = (content_type or "").lower()
    if has_audio_header(b) or not ("l16" in ct or "pcm" in ct):
        return b, content_type
    rate = 24000
    m = _RATE_RE.search(ct)
    if m and 8000 <= int(m.group(1)) <= 96000:
        rate = int(m.group(1))
    return pcm_to_wav(b, rate, 1, 16), "audio/wav"


def pcm_to_wav(pcm: bytes, rate: int, channels: int, bits: int) -> bytes:
    """Prepend a 44-byte RIFF/WAVE header to little-endian PCM samples."""
    clamp32 = lambda n: max(0, min(int(n), 0xFFFFFFFF))  # noqa: E731
    clamp16 = lambda n: max(0, min(int(n), 0xFFFF))      # noqa: E731
    return (b"RIFF" + struct.pack("<I", clamp32(36 + len(pcm))) + b"WAVEfmt " + struct.pack("<I", 16)
            + struct.pack("<H", 1) + struct.pack("<H", clamp16(channels)) + struct.pack("<I", clamp32(rate))
            + struct.pack("<I", clamp32(rate * channels * bits // 8)) + struct.pack("<H", clamp16(channels * bits // 8))
            + struct.pack("<H", clamp16(bits)) + b"data" + struct.pack("<I", clamp32(len(pcm))) + pcm)


def mime_from_filename(name: str) -> str:
    """The audio type a file name stands for."""
    low = (name or "").lower()
    if low.endswith(".mp3"):
        return "audio/mpeg"
    if low.endswith(".wav"):
        return "audio/wav"
    if low.endswith(".m4a"):
        return "audio/mp4"
    if low.endswith(".ogg"):
        return "audio/ogg"
    if low.endswith(".flac"):
        return "audio/flac"
    if low.endswith(".webm"):
        return "audio/webm"
    return "application/octet-stream"
