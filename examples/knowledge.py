"""Ask questions about your own files, inside a Python program (no server).

Usage::

    export GROQ_API_KEY=gsk_...
    python examples/knowledge.py "How many days of leave do I get?"
    python examples/knowledge.py -f manual.pdf "How do I clear ERR-4021?"

A chat model is enough: without an embedding provider the files are found by their words. With one (category
"embed", for example GEMINI_API_KEY) they are found by meaning too. If you add an embedding provider later, call
``svc.reindex("default", "docs")`` once.
"""
from __future__ import annotations

import argparse
import os
import sys

import airouter
import airouter.rag as rag

SAMPLE = """# Staff handbook

## Leave

Full-time staff get 25 days of paid leave a year. Part-time staff get 15 days.

## Printer

ERR-4021 means paper is stuck. Open the rear door and pull the paper out.
"""


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-f", "--file", help="a PDF, Word, HTML, Markdown or text file (default: a small sample)")
    p.add_argument("--db", default="airouter.db", help="SQLite file; knowledge bases are kept in it")
    p.add_argument("question", nargs="*")
    a = p.parse_args()
    question = " ".join(a.question) or "How many days of leave do I get?"

    c = airouter.open(airouter.Options(db=a.db))
    try:
        # Models whose key is in the environment: chat ("text") and, if you have one, embeddings ("embed").
        c.add_free_pool({k: os.environ.get(k, "") for k in ("GROQ_API_KEY", "GEMINI_API_KEY")},
                        categories=["text", "embed"])
        svc = rag.new(c)

        # 1. Create the knowledge base once; the next run finds it in the database.
        try:
            svc.create_kb("default", "Docs")
        except rag.ExistsError:
            pass  # created by an earlier run

        # 2. Add a file. The same content is not stored twice.
        name, data = "handbook.md", SAMPLE.encode()
        if a.file:
            with open(a.file, "rb") as f:
                name, data = os.path.basename(a.file), f.read()
        added = svc.ingest("default", "docs", name, data)
        if added.note:
            print("note:", added.note, file=sys.stderr)

        # 3. Ask. verify checks in code that the answer cites a source and that its numbers are in it.
        ans = svc.ask("default", rag.AskRequest(kb="docs", question=question, verify=True))
        print(ans.answer)
        for s in ans.citations:
            if s.cited:
                print(f"  [{s.n}] {s.file}" + (f", page {s.page}" if s.page else ""))
    except airouter.AirouterError as e:
        print("error:", e, file=sys.stderr)
        return 1
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
