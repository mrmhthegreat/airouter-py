"""Reading PDFs: text per page with ``pdftotext`` when it is installed and with the ``pypdf`` package otherwise,
and page pictures for OCR."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any

from .base import BadInputError, UnsupportedFileError
from .chunk import Section

READ_TIMEOUT = 90.0


@dataclass
class PdfRead:
    sections: list[Section] = field(default_factory=list)  # pages that have text
    pages: int = 0
    blank: list[int] = field(default_factory=list)  # page numbers without a text layer (scans, pictures)
    engine: str = ""


@dataclass
class PageImages:
    files: list[tuple[str, bytes]] = field(default_factory=list)  # (mime type, file content)
    error: str = ""


def has_text(s: str) -> bool:
    n = 0
    for c in s:
        if c.isalnum():
            n += 1
            if n >= 8:
                return True
    return False


def read_pdf(data: bytes) -> PdfRead:
    tool_err = ""
    pages: list[str] = []
    engine = ""
    exe = shutil.which("pdftotext")
    if exe:
        try:
            pages, engine = _pdftotext(exe, data), "pdftotext"
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            tool_err = str(e)
    if not engine:
        try:
            pages, engine = read_with_pypdf(data), "pypdf"
        except BadInputError as e:
            if tool_err:
                raise BadInputError(f"pdftotext could not read this PDF: {tool_err}") from e
            raise
    if not pages:
        raise BadInputError("no pages found in this PDF")
    out = PdfRead(pages=len(pages), engine=engine)
    for i, t in enumerate(pages, 1):
        if has_text(t):
            out.sections.append(Section(t, page=i))
        else:
            out.blank.append(i)
    return out


def read_with_pypdf(data: bytes) -> list[str]:
    """The text of each page, read by ``pypdf`` in a separate process."""
    res = _worker("text", data)
    if res.get("encrypted"):
        raise UnsupportedFileError("this PDF is password-protected; remove the password first")
    if res.get("error"):
        raise BadInputError(res["error"])
    return res["pages"]


def _pdftotext(exe: str, data: bytes) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="airouter-rag-") as d:
        path = os.path.join(d, "in.pdf")
        with open(path, "wb") as f:
            f.write(data)
        p = subprocess.run([exe, "-enc", "UTF-8", path, "-"], capture_output=True, timeout=READ_TIMEOUT,  # noqa: S603
                           check=False)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip()[:300] or f"exit code {p.returncode}")
    pages = p.stdout.decode("utf-8", "replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()  # pdftotext ends every page, the last one included, with a form feed
    return pages


def _worker(mode: str, data: bytes, pages: list[int] | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="airouter-rag-") as d:
        src, dst, imgs = os.path.join(d, "in.pdf"), os.path.join(d, "out.json"), os.path.join(d, "img")
        os.mkdir(imgs)
        with open(src, "wb") as f:
            f.write(data)
        args = [mode, src, dst] + ([imgs] + [str(p) for p in pages or []] if mode == "images" else [])
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p), "PYTHONIOENCODING": "utf-8"}
        try:
            subprocess.run([sys.executable, "-m", "airouter.rag._pdfworker", *args], cwd=imgs, env=env,  # noqa: S603
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=READ_TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            return {"error": "reading this PDF took too long"}
        except OSError as e:
            return {"error": f"could not start the PDF reader: {e}"}
        try:
            with open(dst, encoding="utf-8") as f:
                res = json.load(f)
        except (OSError, ValueError):
            return {"error": "this PDF could not be read"}
        for ent in res.get("images", {}).values():
            loaded = []
            for mime, name in ent["files"]:
                with open(os.path.join(imgs, os.path.basename(name)), "rb") as f:
                    loaded.append((mime, f.read()))
            ent["files"] = loaded
        return res


def page_images(data: bytes, pages: list[int]) -> tuple[dict[int, PageImages], str]:
    """The pictures drawn on the given pages, and an error when the file could not be opened."""
    res = _worker("images", data, pages)
    if res.get("error"):
        return {}, res["error"]
    return {int(n): PageImages(e["files"], e["error"]) for n, e in res["images"].items()}, ""


def render_page(data: bytes, page: int) -> tuple[str, bytes]:
    """Draw one page as a picture with pdftoppm (poppler-utils), for scans in formats that cannot be decoded
    here (CCITT, JBIG2, JPEG 2000)."""
    exe = shutil.which("pdftoppm")
    if not exe:
        raise RuntimeError("pdftoppm is not installed")
    with tempfile.TemporaryDirectory(prefix="airouter-rag-") as d:
        src = os.path.join(d, "in.pdf")
        with open(src, "wb") as f:
            f.write(data)
        p = subprocess.run([exe, "-png", "-r", "200", "-gray", "-f", str(page), "-l", str(page),  # noqa: S603
                            "-singlefile", src, os.path.join(d, "out")], capture_output=True, timeout=60, check=False)
        try:
            with open(os.path.join(d, "out.png"), "rb") as f:
                return "image/png", f.read()
        except OSError:
            raise RuntimeError(f"pdftoppm failed (exit code {p.returncode})") from None
