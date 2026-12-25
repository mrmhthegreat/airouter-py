"""The ``knowledge`` command: your own documents as a searchable knowledge base that models answer from."""
from __future__ import annotations

import argparse
import json as _json
import os
import sys
import time
from typing import Any

from .cli_ext import _table
from .types import DEFAULT_TENANT_ID

USAGE = """usage: knowledge create NAME [-embed-provider P] [-chunk-tokens 400]
       knowledge list
       knowledge add KB FILE|URL...         PDF, DOCX, HTML, Markdown, text, or a web page address
                                            [-meta key=value]... [-ocr tesseract|vision|off]
       knowledge docs KB
       knowledge rm KB [DOC_ID]             a document, or (without DOC_ID) the whole knowledge base
       knowledge search KB QUESTION...      the best matching chunks
       knowledge ask KB QUESTION...         an answer with citations, written word by word
                                            [-filter key=value]... [-rerank] [-verify] [-no-rewrite] [-no-stream]
       knowledge reindex KB [-embed-provider P]   embed everything again (another model, or the first one)

No embedding provider? Knowledge bases then search by words only; add one later and run reindex."""


def _pairs(items: list[str]) -> dict[str, str]:
    out = {}
    for it in items:
        k, eq, v = it.partition("=")
        if not eq or not k.strip():
            raise SystemExit(f"{it!r} is not key=value")
        out[k.strip()] = v
    return out


def _clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s[:n] + "…" if len(s) > n else s


def cmd_knowledge(args: list[str], open_router) -> None:
    from . import rag
    if not args or args[0] in ("-h", "--help", "help"):
        raise SystemExit(USAGE)
    sub, rest = args[0], args[1:]
    p = argparse.ArgumentParser(prog=f"airouter knowledge {sub}", usage=USAGE.removeprefix("usage: "), allow_abbrev=False)
    p.add_argument("-db", default=os.environ.get("AIROUTER_DB", "") or "airouter.db")
    p.add_argument("-tenant", default=DEFAULT_TENANT_ID)
    p.add_argument("-embed-provider", default="", help="(create, reindex) the embedding provider to use")
    p.add_argument("-chunk-tokens", type=int, default=0, help="(create) chunk size in tokens (default 400)")
    p.add_argument("-local-vectors", action="store_true",
                   help="(create) keep vectors in the database even when Qdrant is configured")
    p.add_argument("-k", type=int, default=6, help="(search, ask) how many chunks")
    p.add_argument("-mode", default="hybrid", help="(search, ask) hybrid | vector | keyword")
    p.add_argument("-provider", default="", help="(ask) chat provider to use")
    p.add_argument("-conversation", default="", help="(ask) conversation id, so follow-up questions have context")
    p.add_argument("-json", action="store_true", help="JSON output")
    p.add_argument("-meta", action="append", default=[], help="(add) a label for the file, key=value; repeat for several")
    p.add_argument("-filter", action="append", default=[], help="(search, ask) only files with this label, key=value")
    p.add_argument("-verify", action="store_true",
                   help="(ask) check that the answer cites its sources and that every number in it is in them")
    p.add_argument("-rerank", action="store_true", help="(search, ask) have a model re-score the best matches")
    p.add_argument("-no-rewrite", action="store_true", help="(ask) do not rewrite follow-up questions before searching")
    p.add_argument("-no-stream", action="store_true", help="(ask) print the answer when it is complete")
    p.add_argument("-ocr", default="", help="(add) scanned PDF pages: tesseract (default when installed), vision (page "
                                            "pictures go to that provider) or off")
    p.add_argument("-ocr-lang", default="", help="(add) tesseract language, default eng")
    p.add_argument("pos", nargs="*")
    ns = p.parse_intermixed_args(rest)
    pos: list[str] = ns.pos
    svc = rag.new(open_router(ns.db)).configure_from_env()
    note = lambda s: print(s, file=sys.stderr)  # noqa: E731
    pj = lambda v: print(_json.dumps(v, indent=2, ensure_ascii=False))  # noqa: E731

    def need(n: int, usage: str) -> None:
        if len(pos) < n:
            raise SystemExit("usage: knowledge " + usage)

    def where(file: str, page: int, section: str = "") -> str:
        return file + (f" p.{page}" if page else "") + (f" · {section}" if section else "")

    if sub == "create":
        need(1, "create NAME")
        kb = svc.create_kb(ns.tenant, " ".join(pos), embed_provider=ns.embed_provider, chunk_tokens=ns.chunk_tokens,
                           local_vectors=ns.local_vectors)
        if ns.json:
            pj(kb.to_dict())
            return
        print(f'created knowledge base "{kb.id}". Add documents with: knowledge add {kb.id} FILE...')
    elif sub == "list":
        kbs = svc.list_kbs(ns.tenant)
        if ns.json:
            pj({"knowledge": [k.to_dict() for k in kbs]})
            return
        _table([["ID", "NAME", "DOCUMENTS", "CHUNKS", "EMBEDDING MODEL"]] + [
            [k.id, k.name, str(k.docs), str(k.chunks),
             k.model or ("none: keyword search only" if k.keyword_only else "(set by the first document)")] for k in kbs])
    elif sub == "add":
        need(2, "add KB FILE...")
        opts = rag.IngestOptions(meta=_pairs(ns.meta), ocr=ns.ocr, ocr_language=ns.ocr_lang)
        failed = 0
        for path in pos[1:]:
            try:
                if path.startswith(("http://", "https://")):
                    res = svc.ingest_url(ns.tenant, pos[0], path, opts)
                else:
                    with open(path, "rb") as f:
                        res = svc.ingest(ns.tenant, pos[0], os.path.basename(path), f.read(), opts)
            except Exception as e:  # noqa: BLE001 - one file must not stop the others
                note(f"{path}: {getattr(e, 'strerror', None) or e}")
                failed += 1
                continue
            if res.skipped:
                print(f"{path}: skipped ({res.note})")
                continue
            print(f"{path}: {'replaced' if res.replaced else 'added'}, {res.chunks} chunks")
            if res.note:
                print(f"  note: {res.note}")
        if failed:
            raise SystemExit(f"{failed} file(s) failed")
    elif sub == "docs":
        need(1, "docs KB")
        docs = svc.list_docs(ns.tenant, pos[0])
        if ns.json:
            pj({"documents": [d.to_dict() for d in docs]})
            return
        _table([["ID", "FILE", "KIND", "CHUNKS", "ADDED", "LABELS"]] + [
            [d.id, d.name, d.kind, str(d.chunks), time.strftime("%Y-%m-%d %H:%M", time.localtime(d.created_ns / 1e9)),
             " ".join(f"{k}={v}" for k, v in sorted(d.meta.items()))] for d in docs])
    elif sub == "rm":
        need(1, "rm KB [DOC_ID]")
        if len(pos) >= 2:
            svc.delete_doc(ns.tenant, pos[0], pos[1])
        else:
            svc.delete_kb(ns.tenant, pos[0])
        print("deleted")
    elif sub == "search":
        need(2, "search KB QUESTION...")
        found = svc.search(ns.tenant, rag.SearchRequest(kb=pos[0], query=" ".join(pos[1:]), k=ns.k, mode=ns.mode,
                                                        filter=_pairs(ns.filter), rerank=ns.rerank))
        if ns.json:
            pj(found.to_dict())
            return
        for n in (found.degraded, found.rerank_note):
            if n:
                note("note: " + n)
        for i, h in enumerate(found.hits, 1):
            print(f"[{i}] {where(h.chunk.doc_name, h.chunk.page, h.chunk.section)}\n    {_clip(h.chunk.text, 240)}")
        if not found.hits:
            print("nothing found")
    elif sub == "ask":
        need(2, "ask KB QUESTION...")
        streaming = not ns.json and not ns.no_stream
        ans = svc.ask(ns.tenant, rag.AskRequest(
            kb=pos[0], question=" ".join(pos[1:]), k=ns.k, mode=ns.mode, provider=ns.provider, verify=ns.verify,
            conversation_id=ns.conversation, filter=_pairs(ns.filter), rerank=ns.rerank,
            rewrite=False if ns.no_rewrite else None),
            on_token=(lambda s: print(s, end="", flush=True)) if streaming else None)
        if ns.json:
            pj(ans.to_dict())
            return
        print("" if streaming else ans.answer)
        if ans.rewritten_query:
            note("searched for: " + ans.rewritten_query)
        for n in (ans.rerank_note, ans.degraded):
            if n:
                note("note: " + n)
        v: Any = ans.verified
        if v is not None and not v.passed:
            note(f"not verified: {v.reason} {' '.join(v.unsupported_numbers)} - the model wrote: {ans.rejected_answer}")
        for c in ans.citations:
            if c.cited:
                print(f"  [{c.n}] {where(c.file, c.page)}")
    elif sub == "reindex":
        need(1, "reindex KB [-embed-provider P]")
        kb = svc.reindex(ns.tenant, pos[0], ns.embed_provider)
        print(f'"{kb.id}" now uses {kb.model} ({kb.dims} dimensions)')
    else:
        raise SystemExit(f"unknown knowledge command {sub!r} (create|list|add|docs|rm|search|ask|reindex)")
