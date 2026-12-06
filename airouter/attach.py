"""File attachments: detection, validation and reading files as text.

Python port of ``pkg/router/attach.go``.

Callers attach images, PDFs, audio, text and Word documents to a message. The
router detects what each file *is* from its bytes (names and declared MIME types
are only hints), checks limits, and either sends the file natively to a model that
can take it or reads it as text for models that cannot.
"""
from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import threading
import zipfile
from dataclasses import dataclass, field
from typing import Optional
from xml.etree import ElementTree

from .types import (
    ATTACH_AUDIO,
    ATTACH_IMAGE,
    ATTACH_PDF,
    ATTACH_TEXT,
    Attachment,
    BadRequestError,
    Message,
    truncate,
)

# Limits for attachments on one request.
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 20 << 20     # per file
MAX_ATTACHMENTS_TOTAL = 40 << 20    # all files together
MAX_TEXT_CHARS = 200_000            # characters of one file put into the prompt
MAX_TOTAL_TEXT_CHARS = 400_000      # characters of all files together

ERR_NO_PDF_TEXT = ("reading PDFs as text needs pdftotext (apt install poppler-utils), the pypdf package "
                   "(pip install airouter-py[pdf]) or a model with the pdf capability")


# ---------------------------------------------------------------------------
# PDF text (replaceable in tests)
# ---------------------------------------------------------------------------


def _pypdf():
    try:
        import pypdf  # type: ignore[import-not-found]
        return pypdf
    except ImportError:
        return None


def pdf_text_available() -> bool:
    """Whether PDFs can be converted to text here (poppler's ``pdftotext`` or the ``pypdf`` package)."""
    return shutil.which("pdftotext") is not None or _pypdf() is not None


def pdf_to_text(data: bytes) -> str:
    """Extract text from a PDF. Missing tooling is reported, never ignored."""
    exe = shutil.which("pdftotext")
    if exe:
        try:
            p = subprocess.run([exe, "-layout", "-q", "-", "-"], input=data, capture_output=True,  # noqa: S603
                               timeout=30, check=False)
        except subprocess.TimeoutExpired as e:
            raise ValueError("pdftotext timed out") from e
        if p.returncode != 0:
            raise ValueError("pdftotext failed: " + truncate(p.stderr.decode("utf-8", "replace"), 200))
        return p.stdout[: 8 << 20].decode("utf-8", "replace")  # a hostile PDF must not fill memory
    pypdf = _pypdf()
    if pypdf is None:
        raise ValueError(ERR_NO_PDF_TEXT)
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        return "\n".join((pg.extract_text() or "") for pg in reader.pages)[: 8 << 20]
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"pypdf failed: {e}") from e


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def detect_kind(a: Attachment) -> tuple[str, str, bool]:
    """Decide what a file is from its bytes. Returns ``(kind, mime, is_docx)``.

    Raises :class:`BadRequestError` for files airouter cannot use.
    """
    b = a.data
    if len(b) == 0:
        raise BadRequestError(f"attachment {a.filename!r} is empty")
    if b.startswith(b"\x89PNG"):
        return ATTACH_IMAGE, "image/png", False
    if b.startswith(b"\xff\xd8\xff"):
        return ATTACH_IMAGE, "image/jpeg", False
    if b.startswith(b"GIF8"):
        return ATTACH_IMAGE, "image/gif", False
    if len(b) > 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return ATTACH_IMAGE, "image/webp", False
    if b.startswith(b"%PDF"):
        return ATTACH_PDF, "application/pdf", False
    if len(b) > 12 and b[:4] == b"RIFF" and b[8:12] == b"WAVE":
        return ATTACH_AUDIO, "audio/wav", False
    if b.startswith(b"ID3") or (len(b) > 2 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0):
        return ATTACH_AUDIO, "audio/mpeg", False
    if b.startswith(b"OggS"):
        return ATTACH_AUDIO, "audio/ogg", False
    if b.startswith(b"fLaC"):
        return ATTACH_AUDIO, "audio/flac", False
    if len(b) > 12 and b[4:8] == b"ftyp":
        return ATTACH_AUDIO, "audio/mp4", False
    if b.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(b)) as zf:
                if "word/document.xml" in zf.namelist():
                    return ATTACH_TEXT, _DOCX_MIME, True
        except zipfile.BadZipFile:
            pass
        raise BadRequestError(
            f"attachment {a.filename!r} is a zip-based file (xlsx, pptx, zip ...) that airouter cannot read; "
            "send a PDF, a Word .docx, an image or a text file")
    if b"\x00" in b[:8192]:
        raise BadRequestError(f"attachment {a.filename!r} is a binary file of an unsupported type")
    return ATTACH_TEXT, "text/plain", False


def decode_text(b: bytes) -> str:
    """UTF-8 (BOM removed), else Latin-1."""
    if b.startswith(b"\xef\xbb\xbf"):
        b = b[3:]
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("latin-1")


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_text(data: bytes) -> str:
    """Extract the paragraphs of a Word document."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ValueError(f"not a valid .docx file: {e}") from e
    with zf:
        try:
            info = zf.getinfo("word/document.xml")
        except KeyError as e:
            raise ValueError("not a Word document (no word/document.xml)") from e
        if info.file_size > 64 << 20:
            raise ValueError("broken .docx content: document.xml is too large")
        raw = zf.read(info)
    out: list[str] = []
    try:
        for _ev, el in ElementTree.iterparse(io.BytesIO(raw), events=("end",)):
            tag = el.tag
            if tag == _W + "t":
                out.append(el.text or "")
            elif tag == _W + "tab":
                out.append("\t")
            elif tag in (_W + "br", _W + "cr"):
                out.append("\n")
            elif tag == _W + "p":
                out.append("\n")
    except ElementTree.ParseError as e:
        raise ValueError(f"broken .docx content: {e}") from e
    return "".join(out).strip()


def text_block(name: str, text: str, note: str) -> str:
    """Format a file's text for the prompt."""
    s = f"\n\n--- Attached file: {name} ---\n{text.rstrip(chr(10))}"
    if note:
        s += f"\n[{note}]"
    return s + f"\n--- End of {name} ---"


def sha256_hex(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------------------
# items and sets
# ---------------------------------------------------------------------------


@dataclass
class AttachItem:
    """One attached file after detection."""

    msg: int                 # index of the message it belongs to
    att: Attachment
    kind: str
    mime: str
    name: str
    sha: str
    docx: bool = False       # kind is "text" but the bytes are a Word file
    _mu: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _text_done: bool = False
    _text: str = ""
    _text_note: str = ""
    _text_err: Optional[Exception] = None
    _conv: Optional[bytes] = None  # audio converted to mp3, when needed

    def read_text(self, budget: Optional[list[int]] = None) -> tuple[str, str]:
        """The file's text (memoized) and a note. ``budget`` is a one-element list holding the
        characters still available for all files of the request; it is reduced by what this file
        uses. Raises the stored error for a file that cannot be read."""
        with self._mu:
            if self._text_done:
                if self._text_err:
                    raise self._text_err
                return self._text, self._text_note
            self._text_done = True
            note = ""
            try:
                if self.kind == ATTACH_PDF:
                    raw = pdf_to_text(self.att.data)
                    if not raw.strip():
                        note = ("no text found: this looks like a scanned PDF (images only). "
                                "Use a model with the pdf or vision capability")
                elif self.docx:
                    raw = docx_text(self.att.data)
                else:
                    raw = decode_text(self.att.data)
            except Exception as e:  # noqa: BLE001
                self._text_err = e
                raise
            limit = MAX_TEXT_CHARS
            if budget is not None and budget[0] < limit:
                limit = budget[0]
            if len(raw) > limit:
                raw = raw[:limit]
                note = f"truncated to {limit} characters"
            if budget is not None:
                budget[0] = max(0, budget[0] - len(raw))
            self._text, self._text_note = raw, note
            return raw, note

    def audio_as_mp3(self) -> bytes:
        from .convert import convert_audio
        with self._mu:
            if self._conv is None:
                self._conv = convert_audio(self.att.data, "mp3")[0]
            return self._conv


@dataclass
class AttachSet:
    """Every attachment of one request, detected once and shared by all attempts."""

    items: list[AttachItem] = field(default_factory=list)

    def has(self) -> bool:
        return bool(self.items)


def new_attach_set(msgs: list[Message]) -> AttachSet:
    """Detect and validate every attachment of the messages."""
    s = AttachSet()
    total = 0
    for mi, m in enumerate(msgs):
        if m.attachments and m.role != "user":
            raise BadRequestError("attachments are only allowed on user messages")
        for a in m.attachments:
            if len(s.items) >= MAX_ATTACHMENTS:
                raise BadRequestError(f"at most {MAX_ATTACHMENTS} attachments per request")
            if len(a.data) > MAX_ATTACHMENT_BYTES:
                raise BadRequestError(f"attachment {a.filename!r} is larger than {MAX_ATTACHMENT_BYTES >> 20} MB")
            total += len(a.data)
            if total > MAX_ATTACHMENTS_TOTAL:
                raise BadRequestError(f"attachments are larger than {MAX_ATTACHMENTS_TOTAL >> 20} MB together")
            kind, mime, docx = detect_kind(a)
            name = a.filename or f"attachment-{len(s.items) + 1}"
            s.items.append(AttachItem(msg=mi, att=a, kind=kind, mime=mime, name=name,
                                      sha=sha256_hex(a.data), docx=docx))
    # Text and Word files are cheap to read: do it now so a broken file fails the request up front.
    budget = [MAX_TOTAL_TEXT_CHARS]
    for it in s.items:
        if it.kind != ATTACH_TEXT:
            continue
        try:
            it.read_text(budget)
        except Exception as e:  # noqa: BLE001
            raise BadRequestError(f"cannot read {it.name!r}: {e}") from e
    return s


_ = re  # (re is kept for parity with caps patterns elsewhere)
