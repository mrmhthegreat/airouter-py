"""Reads one PDF in a process of its own.

The file is untrusted: a damaged or hostile PDF must end as an error, never as a crash or a request that runs
for minutes. A separate process can be stopped when it takes too long and is limited in memory.

usage: python -m airouter.rag._pdfworker text IN.pdf OUT.json
       python -m airouter.rag._pdfworker images IN.pdf OUT.json DIR PAGE...
"""
from __future__ import annotations

import json
import os
import struct
import sys
import zlib
from typing import Any

MEMORY_LIMIT = 3 << 30
MAX_IMAGES_PAGE = 4
MIN_IMAGE_SIDE = 120
MAX_IMAGE_PIXELS = 120_000_000


class ImageError(Exception):
    """A picture that cannot be read here (the page can still be drawn with pdftoppm)."""


def png(w: int, h: int, depth: int, color: int, rows: bytes, row: int, palette: bytes = b"") -> bytes:
    """A PNG file from raw samples, which a PDF stores in the same layout."""
    def part(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    raw = b"".join(b"\0" + rows[y * row:(y + 1) * row] for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, color, 0, 0, 0))
            + (part(b"PLTE", palette) if palette else b"") + part(b"IDAT", zlib.compress(raw, 6)) + part(b"IEND", b""))


def _color(cs: Any) -> tuple[str, int, bytes]:
    """The color space of a picture as ``(kind, components, palette)``."""
    cs = cs.get_object() if cs is not None else None
    name = str(cs[0]) if isinstance(cs, list) and cs else str(cs or "/DeviceGray")
    if name in ("/DeviceGray", "/G", "/CalGray"):
        return "plain", 1, b""
    if name in ("/DeviceRGB", "/RGB", "/CalRGB"):
        return "plain", 3, b""
    if name == "/ICCBased" and len(cs) > 1:
        n = int(cs[1].get_object().get("/N", 0))
        if n in (1, 3):
            return "plain", n, b""
    if name in ("/Indexed", "/I") and len(cs) >= 4:
        _, comps, _ = _color(cs[1])
        table = cs[3].get_object()
        pal = table.get_data() if hasattr(table, "get_data") else getattr(table, "original_bytes", None) or bytes(table)
        if comps == 1:
            pal = bytes(b for x in pal for b in (x, x, x))
        return "indexed", 1, pal
    raise ImageError("unsupported picture colors")


def image_file(st: Any) -> tuple[str, bytes]:
    """Turn a picture of a PDF into a JPEG or PNG file."""
    w, h = int(st.get("/Width", 0)), int(st.get("/Height", 0))
    if w < MIN_IMAGE_SIDE or h < MIN_IMAGE_SIDE or w * h > MAX_IMAGE_PIXELS:
        raise ValueError("no readable picture on the page")
    flt = st.get("/Filter")
    flt = flt.get_object() if flt is not None else []
    names = [str(f) for f in flt] if isinstance(flt, list) else [str(flt)]
    for bad in ("/CCITTFaxDecode", "/CCF", "/JBIG2Decode", "/JPXDecode"):
        if bad in names:
            raise ImageError(f"pictures stored as {bad[1:]} are not supported")
    data = st.get_data()
    if any(n in ("/DCTDecode", "/DCT") for n in names):
        if data.startswith(b"\xff\xd8"):
            return "image/jpeg", data
        raise ImageError("damaged JPEG picture")
    mask = bool(st.get("/ImageMask", False))
    depth = 1 if mask else int(st.get("/BitsPerComponent", 8))
    if depth not in (1, 2, 4, 8):
        raise ImageError("unsupported picture depth")
    kind, comps, pal = ("plain", 1, b"") if mask else _color(st.get("/ColorSpace"))
    if comps == 3 and depth != 8:
        raise ImageError("unsupported picture depth")
    row = (w * comps * depth + 7) // 8
    h = min(h, len(data) // row)  # truncated picture: use the rows that are there
    if h == 0:
        raise ValueError("no readable picture on the page")
    data = data[:row * h]
    dec = st.get("/Decode")
    if kind == "plain" and dec is not None and float(dec.get_object()[0]) == 1:
        data = data.translate(bytes(255 - i for i in range(256)))
    if kind == "indexed":
        pal = pal[:768].ljust(3 << depth, b"\0")
        return "image/png", png(w, h, depth, 3, data, row, pal[:3 << depth])
    return "image/png", png(w, h, depth, 0 if comps == 1 else 2, data, row)


def _drawn_images(reader: Any, page: Any) -> list[Any]:
    """The pictures a page draws, in drawing order (also those inside form objects)."""
    from pypdf.generic import ContentStream
    out: list[Any] = []

    def walk(content: Any, res: Any, depth: int) -> None:
        if content is None or depth > 4:
            return
        xobjects = ((res.get_object() if res is not None else {}).get("/XObject") or {})
        xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
        for operands, op in ContentStream(content, reader).operations:
            if op != b"Do" or not operands or str(operands[0]) not in xobjects:
                continue
            x = xobjects[str(operands[0])].get_object()
            if x.get("/Subtype") == "/Image":
                out.append(x)
            elif x.get("/Subtype") == "/Form":
                walk(x, x.get("/Resources") or res, depth + 1)

    walk(page.get_contents(), page.get("/Resources"), 0)
    return out


def _open(path: str) -> Any:
    import logging

    import pypdf
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    return pypdf.PdfReader(path)


def read_text(path: str) -> dict[str, Any]:
    reader = _open(path)
    if reader.is_encrypted and not reader.decrypt(""):
        return {"encrypted": True}
    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - one damaged page must not lose the others
            pages.append("")
    return {"pages": pages}


def read_images(path: str, out_dir: str, pages: list[int]) -> dict[str, Any]:
    reader = _open(path)
    if reader.is_encrypted:
        reader.decrypt("")
    out: dict[str, Any] = {}
    for n in pages:
        ent: dict[str, Any] = {"files": [], "error": ""}
        out[str(n)] = ent
        try:
            for st in _drawn_images(reader, reader.pages[n - 1]):
                if len(ent["files"]) >= MAX_IMAGES_PAGE:
                    break
                try:
                    mime, data = image_file(st)
                except ValueError:
                    continue  # too small or empty: a logo, a line
                except ImageError as e:
                    ent["error"] = ent["error"] or str(e)
                    continue
                name = f"p{n}-{len(ent['files'])}" + (".jpg" if mime == "image/jpeg" else ".png")
                with open(os.path.join(out_dir, name), "wb") as f:
                    f.write(data)
                ent["files"].append([mime, name])
        except MemoryError:
            raise
        except Exception as e:  # noqa: BLE001
            ent["error"] = ent["error"] or f"could not read the pictures of the page: {type(e).__name__}"
    return {"images": out}


def main(argv: list[str]) -> int:
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    except (ImportError, ValueError, OSError):  # not available on this system
        pass
    mode, src, dst = argv[0], argv[1], argv[2]
    try:
        res = read_text(src) if mode == "text" else read_images(src, argv[3], [int(x) for x in argv[4:]])
    except MemoryError:
        res = {"error": "this PDF expands to far more data than a normal file of its size, so it was not read"}
    except Exception as e:  # noqa: BLE001
        res = {"error": f"this does not look like a readable PDF ({type(e).__name__}: {e})"[:300]}
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(res, f)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
