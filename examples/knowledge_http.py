#!/usr/bin/env python3
"""
Knowledge base over HTTP: talk to a running ``airouter serve`` from any program.

Works with a chat model alone. Without an embedding provider the files are found by their words; add
one later (category "embed", for example Gemini) and call the reindex endpoint to search by meaning too.

RUN:
  pip install requests
  export AIROUTER_URL=http://localhost:8080
  export AIROUTER_KEY=air_...
  python knowledge_http.py                                   # a small sample text
  python knowledge_http.py manual.pdf "How do I clear ERR-4021?"
"""

from __future__ import annotations

import json
import os
import sys

import requests

URL = os.environ.get("AIROUTER_URL", "http://localhost:8080").rstrip("/")
KEY = os.environ.get("AIROUTER_KEY", "")
if not KEY:
    sys.exit("error: set AIROUTER_KEY to your tenant API key (airouter tenant add my-app)")

KB = "example-docs"
SAMPLE = """# Staff handbook

## Leave

Full-time staff get 25 days of paid leave a year. Part-time staff get 15 days.

## Printer

ERR-4021 means paper is stuck. Open the rear door and pull the paper out.
"""

http = requests.Session()
http.headers["Authorization"] = f"Bearer {KEY}"


def check(r: requests.Response) -> requests.Response:
    """Stop with the server's own message when a call fails."""
    if not r.ok:
        try:
            detail = r.json().get("error", r.text)
        except ValueError:
            detail = r.text
        sys.exit(f"error: HTTP {r.status_code}: {detail}")
    return r


# 1. Create the knowledge base. 409 means it is there from an earlier run.
r = http.post(f"{URL}/v1/knowledge", json={"name": "Example docs", "id": KB}, timeout=30)
if r.status_code != 409:
    check(r)

# 2. Add a file. The same file is not stored twice.
if len(sys.argv) > 1:
    with open(sys.argv[1], "rb") as f:
        r = http.post(f"{URL}/v1/knowledge/{KB}/documents",
                      files={"files": (os.path.basename(sys.argv[1]), f)}, timeout=300)
else:
    r = http.post(f"{URL}/v1/knowledge/{KB}/documents",
                  json={"name": "handbook.md", "text": SAMPLE}, timeout=300)
print("added:", json.dumps(check(r).json(), indent=2)[:600])

# 3. Ask. "verify" makes the server check, in code, that the answer cites a source and that every
#    number in it is in that source.
question = sys.argv[2] if len(sys.argv) > 2 else "How many days of leave do full-time staff get?"
ans = check(http.post(f"{URL}/v1/rag/query",
                      json={"kb": KB, "question": question, "verify": True}, timeout=180)).json()
print("\nQ:", question)
print("A:", ans["answer"])
for c in ans["citations"]:
    if c["cited"]:
        page = f", page {c['page']}" if c.get("page") else ""
        print(f"   [{c['n']}] {c['file']}{page}")
if ans.get("degraded"):
    print("note:", ans["degraded"])

# 4. The same, word by word, as server-sent events.
print("\nStreamed: ", end="")
with http.post(f"{URL}/v1/rag/query", json={"kb": KB, "question": question, "stream": True},
               stream=True, timeout=180) as r:
    check(r)
    r.encoding = "utf-8"
    event = ""
    for line in r.iter_lines(decode_unicode=True):
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = json.loads(line[6:])
            if event == "token":
                print(data["text"], end="", flush=True)
            elif event == "error":
                sys.exit(f"\nerror: {data}")
print()
