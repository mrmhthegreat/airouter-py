"""Turning files into text sections with pages and headings."""
from __future__ import annotations

import html
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile

from .base import BadInputError, UnsupportedFileError
from .chunk import Section

MAX_DOCX_XML = 64 << 20


def is_pdf(name: str, data: bytes) -> bool:
    return name.lower().endswith(".pdf") or data.startswith(b"%PDF-")


def extract(name: str, data: bytes) -> tuple[str, list[Section]]:
    """Read a file that is not a PDF. Returns ``(kind, sections)``."""
    ext = os.path.splitext(name.lower())[1]
    if ext == ".docx" or (data.startswith(b"PK\x03\x04") and ext not in (".zip", ".xlsx", ".pptx") and _looks_docx(data)):
        return "docx", parse_docx(data)
    if ext in (".html", ".htm", ".xhtml"):
        return "html", parse_markdown(html_to_markdown(decode_text(data)))
    if ext in (".md", ".markdown"):
        return "markdown", parse_markdown(decode_text(data))
    if not _is_text(data):
        raise UnsupportedFileError(f"unsupported file type: {name} (use PDF, DOCX, HTML, Markdown or plain text)")
    text = decode_text(data)
    if "\f" in text:  # text exported from a PDF keeps its page breaks
        return "text", split_pages(text)
    return "text", parse_markdown(text)


def _is_text(data: bytes) -> bool:
    head = data[:4096]
    if b"\0" in head:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return sum(c < 9 or 13 < c < 32 for c in head) * 100 < len(head)


def decode_text(b: bytes) -> str:
    return b.decode("utf-8-sig", "replace")


def split_pages(text: str) -> list[Section]:
    return [Section(p, page=i) for i, p in enumerate(text.split("\f"), 1) if p.strip()]


# ----- markdown / text --------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")


def parse_markdown(text: str) -> list[Section]:
    """Split text at headings. Headings inside code fences are ignored."""
    out: list[Section] = []
    stack: list[str] = []
    cur: list[str] = []
    head = ""
    fence = False

    def flush() -> None:
        body = "\n".join(cur)
        if body.strip():
            out.append(Section(body, heading=head))
        cur.clear()

    for line in text.replace("\r\n", "\n").split("\n"):
        if line.strip().startswith(("```", "~~~")):
            fence = not fence
        m = None if fence else _HEADING_RE.match(line)
        if m is None:
            cur.append(line)
            continue
        flush()
        depth = len(m.group(1))
        stack = stack[:depth - 1] + [""] * (depth - 1 - len(stack)) + [m.group(2).strip()]
        head = " > ".join(h for h in stack if h)
    flush()
    return out


# ----- html -------------------------------------------------------------------

_DROP_RES = [re.compile(rf"<{t}\b[^>]*>.*?</{t}\s*>", re.I | re.S) for t in (
    "script", "style", "noscript", "svg", "template", "nav", "header", "footer", "aside", "form", "iframe",
    "select", "button")]
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HEAD_RE = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h[1-6]>", re.I | re.S)
_LI_RE = re.compile(r"<li\b[^>]*>", re.I)
_BLOCK_END_RE = re.compile(
    r"</(?:p|div|section|article|main|table|ul|ol|blockquote|pre|figure|dl|tr|li|dd|dt)>|<br\s*/?>", re.I)
_TAG_RE = re.compile(r"<[^>]*>", re.S)
_SPACES_RE = re.compile(r"[ \t\f\v\u00a0]+")
_BLANK_RE = re.compile(r"\n{3,}")


def html_to_markdown(src: str) -> str:
    """Keep the readable part of a web page: the <article> or <main> when there is one, else the body without
    navigation, scripts and footers."""
    m = TITLE_RE.search(src)
    title = html.unescape(_TAG_RE.sub("", m.group(1))).strip() if m else ""
    src = _COMMENT_RE.sub("", src)
    low = src.lower()
    for tag in ("article", "main"):  # the real content, if the page marks it
        lo, hi = low.find("<" + tag), low.rfind("</" + tag)
        if 0 <= lo < hi and len(low) == len(src):
            src = src[lo:hi]
            break
    for rx in _DROP_RES:
        src = rx.sub("", src)
    src = _HEAD_RE.sub(lambda h: f"\n\n{'#' * int(h.group(1))} {' '.join(_TAG_RE.sub('', h.group(2)).split())}\n\n", src)
    src = _TAG_RE.sub("", _BLOCK_END_RE.sub("\n\n", _LI_RE.sub("\n- ", src)))
    lines = [_SPACES_RE.sub(" ", ln).strip() for ln in html.unescape(src).split("\n")]
    out = _BLANK_RE.sub("\n\n", "\n".join(lines)).strip()
    if title and not re.search(r"^# ", out, re.M):
        out = f"# {title}\n\n{out}"
    return out


# ----- docx -------------------------------------------------------------------


def _looks_docx(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return "word/document.xml" in z.namelist()
    except (zipfile.BadZipFile, ValueError):
        return False


def _heading_level(style: str) -> int:
    s = style.lower()
    if s == "title":
        return 1
    m = re.fullmatch(r"heading.*?([1-6])", s)
    return int(m.group(1)) if m else 0


def parse_docx(data: bytes) -> list[Section]:
    """The paragraphs of a Word file. Heading styles become headings."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z, z.open("word/document.xml") as f:
            raw = f.read(MAX_DOCX_XML + 1)
    except KeyError:
        raise UnsupportedFileError("unsupported file type: not a Word document") from None
    except Exception as e:  # noqa: BLE001 - zipfile raises many kinds of errors for damaged files
        raise BadInputError("not a valid .docx file") from e
    if len(raw) > MAX_DOCX_XML:
        raise BadInputError("this .docx expands to far more data than a normal document, so it was not read")
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:  # Word never writes these; they can be used to blow up a parser
        raise BadInputError("damaged .docx (unexpected document type declaration)")
    md: list[str] = []
    try:
        root = ET.fromstring(raw)  # noqa: S314 - entity declarations are refused above
    except ET.ParseError as e:
        raise BadInputError(f"damaged .docx ({e})") from e
    for p in root.iter():
        if p.tag.rsplit("}", 1)[-1] != "p" or "wordprocessingml" not in p.tag:
            continue
        style, text = "", ""
        for el in p.iter():
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "pStyle":
                style = next((v for k, v in el.attrib.items() if k.rsplit("}", 1)[-1] == "val"), "")
            elif tag == "t":
                text += el.text or ""
            elif tag == "tab" and el is not p:
                text += "\t"
            elif tag in ("br", "cr"):
                text += "\n"
        text = text.strip()
        if not text:
            continue
        lvl = _heading_level(style)
        md.append(f"\n{'#' * lvl} {' '.join(text.split())}\n" if lvl else text + "\n")
    secs = parse_markdown("\n".join(md))
    if not secs:
        raise BadInputError("the document has no text")
    return secs
