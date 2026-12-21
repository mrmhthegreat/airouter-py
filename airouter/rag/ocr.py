"""Reading scanned PDF pages with a local tesseract or a vision model."""
from __future__ import annotations

import re
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Callable, Optional

from ..types import Attachment, Request
from . import pdf
from .base import BadInputError
from .chunk import Section

if TYPE_CHECKING:  # pragma: no cover
    from ..router import Router

MAX_OCR_PAGES = 40
OCR_TOTAL_BUDGET = 8 * 60.0

OCR_PROMPT = (
    "Transcribe all the text in this page image exactly as written, in reading order. Keep line breaks between "
    "paragraphs and write tables as plain lines. Output only the transcription, with no comments. If there is no "
    "text, output nothing.")

Engine = tuple[str, Callable[[str, bytes], str]]  # name, read(mime, picture) -> text


def _tesseract(exe: str, lang: str) -> Callable[[str, bytes], str]:
    def read(_mime: str, img: bytes) -> str:
        p = subprocess.run([exe, "stdin", "stdout", "-l", lang], input=img, capture_output=True,  # noqa: S603
                           timeout=120, check=False)
        if p.returncode != 0:
            raise RuntimeError("tesseract: " + p.stderr.decode("utf-8", "replace").strip()[:300])
        return p.stdout.decode("utf-8", "replace")
    return read


def _vision(r: "Router", tenant: str, provider: str) -> Callable[[str, bytes], str]:
    def read(mime: str, img: bytes) -> str:
        return r.generate(Request(
            tenant_id=tenant, system=OCR_PROMPT, prompt="Transcribe this page.", provider=provider, no_history=True,
            attachments=[Attachment("page.jpg" if mime == "image/jpeg" else "page.png", mime, img)])).text
    return read


def pick_engine(r: "Router", tenant: str, mode: str, lang: str, provider: str) -> tuple[Optional[Engine], str]:
    """The engine for a mode, or None and the reason why there is none."""
    lang = lang or "eng"
    if not re.fullmatch(r"[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*", lang):
        raise BadInputError(f"ocr_language {lang!r} is not a tesseract language (example: eng or eng+urd)")
    if mode == "off":
        return None, "OCR is off"
    if mode == "vision":
        return ("vision model", _vision(r, tenant, provider)), ""
    if mode in ("", "tesseract"):
        exe = shutil.which("tesseract")
        if exe:
            return ("tesseract", _tesseract(exe, lang)), ""
        return None, "tesseract is not installed" + (
            "" if mode else " (ask for ocr=vision to use a vision model instead)")
    raise BadInputError(f"unknown ocr mode {mode!r} (use tesseract, vision or off)")


def read_pages(data: bytes, blank: list[int], engine: Engine) -> tuple[list[Section], str]:
    """Read the pages that have no text layer. Returns the text of the pages that could be read, and a note about
    the ones that could not."""
    name, read = engine
    deadline = time.monotonic() + OCR_TOTAL_BUDGET
    todo, skipped = blank[:MAX_OCR_PAGES], len(blank[MAX_OCR_PAGES:])
    images, err = pdf.page_images(data, todo)
    if err:
        return [], "could not open the page pictures: " + err
    secs: list[Section] = []
    first_err = ""
    failed = stopped = 0
    for i, pn in enumerate(todo):
        if time.monotonic() > deadline:
            stopped = len(todo) - i
            break
        ent = images.get(pn) or pdf.PageImages()
        imgs = ent.files
        if not imgs and ent.error:  # a picture type that cannot be decoded: have poppler draw the page
            try:
                imgs = [pdf.render_page(data, pn)]
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                first_err = first_err or f"{ent.error} (and the page could not be drawn: {e})"
        texts = []
        for mime, img in imgs:
            try:
                t = read(mime, img)
            except Exception as e:  # noqa: BLE001 - one page must not lose the others
                first_err = first_err or str(e)
                failed += 1
                continue
            if pdf.has_text(t):
                texts.append(t.strip())
        if texts:
            secs.append(Section("\n\n".join(texts), page=pn))
    notes = []
    if secs:
        notes.append(f"read {len(secs)} scanned page(s) with {name}")
    if skipped:
        notes.append(f"{skipped} more page(s) were not read (limit {MAX_OCR_PAGES} pages per file)")
    if stopped:
        notes.append(f"{stopped} page(s) were not read because OCR took too long")
    if first_err and (failed or not secs):
        notes.append("some pages could not be read: " + first_err)
    return secs, "; ".join(notes)
