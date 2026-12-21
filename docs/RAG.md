# Knowledge bases (RAG)

Put your own documents in a **knowledge base**, then ask questions. airouter finds the
passages that matter and has a chat model answer from them, with citations. It all runs
inside airouter: no extra service, and the vectors live in the same SQLite file as the rest.

```
upload ─► read text ─► cut into chunks ─► embed (one pinned model) ─► store
question ─► embed ─► vector search + keyword search ─► merge ─► chat model ─► answer [1][2]
```

## Quick start

```bash
airouter knowledge create "Office docs"            # id: office-docs
airouter knowledge add office-docs manual.pdf policy.docx faq.md
airouter knowledge ask office-docs "How many days of annual leave do I get?"
```

You need one chat provider. An embedding provider (category `embed`, for example Gemini, Mistral, Ollama
`nomic-embed-text`) makes search work by meaning as well as by words; without one, see
[No embedding provider](#no-embedding-provider). More on vectors: [EMBEDDINGS.md](EMBEDDINGS.md).

Over HTTP (a tenant key, or the operator token with `X-Tenant-ID`):

```bash
curl -X POST $URL/v1/knowledge -H "Authorization: Bearer $KEY" -d '{"name":"Office docs"}'
curl -X POST $URL/v1/knowledge/office-docs/documents -H "Authorization: Bearer $KEY" \
     -F files=@manual.pdf -F files=@faq.md
curl -X POST $URL/v1/rag/query -H "Authorization: Bearer $KEY" \
     -d '{"kb":"office-docs","question":"How do I clear error ERR-4021?"}'
```

The answer:

```json
{
  "answer": "Open the rear door and remove the jammed paper [1].",
  "citations": [{"n": 1, "file": "manual.pdf", "page": 4, "section": "Paper jam", "text": "…", "cited": true}],
  "grounded": true, "mode": "hybrid", "provider": "groq", "model": "llama-3.3-70b-versatile"
}
```

## What it reads

| File | How |
|---|---|
| Markdown, plain text (`.md .txt` and similar) | split at `#` headings; the heading path (`Manual > Paper jam`) is kept |
| PDF | text per page, so citations carry the page number. Uses `pdftotext` (poppler-utils) when it is installed, otherwise the bundled `pypdf` package (see [PDFs](#pdfs-and-scans)). Scanned pages can be read with OCR |
| Word (`.docx`) | paragraphs; Heading styles become sections |
| HTML | the `<article>` or `<main>` part; navigation, scripts, footers are dropped |
| A web address | the page is downloaded by the server and read as above; see [Adding a page by address](#adding-a-page-by-address) |

Up to 20 MB per file. Uploading the same content twice is skipped; uploading a file with the
same name and new content replaces the old one.

## PDFs and scans

PDFs are read with `pdftotext` (poppler-utils) when it is installed, and with the `pypdf` package, which is
installed with airouter, when it is not. Unusual files may read better with poppler. Password-protected files are
refused.

The file is treated as untrusted. `pypdf` runs in a process of its own that is limited in memory (on Linux and macOS) and stopped
after 90 seconds, so a damaged or hostile file ends as an error and not as a crash of your server.

A page with no text is a scan or a picture. What happens depends on `ocr` (a form field or JSON
field when you add the file; `-ocr` in the CLI):

| `ocr` | What it does |
|---|---|
| empty (default) | uses the `tesseract` program if it is installed, locally; otherwise scanned pages are skipped and the result says so |
| `tesseract` | the same, but an error if tesseract is missing. `ocr_language` picks the language (default `eng`) |
| `vision` | sends each page picture to a vision-capable chat model through the router. **The picture leaves your machine for that provider.** `ocr_provider` pins which one |
| `off` | never |

The pictures are taken straight from the PDF (JPEG and Flate images). Scans stored as CCITT, JBIG2
or JPEG 2000 are drawn with `pdftoppm` when it is installed. At most 40 pages per file are
read this way, and a file is refused if it has no text at all and OCR could not run. OCR calls are
not saved in History.

## Adding a page by address

`POST /v1/knowledge/{kb}/documents` with `{"url": "https://..."}` (or `{"urls": [...]}`; `knowledge add KB https://...` in the CLI)
downloads the page on the server and adds it. Pages, plain text, Markdown, PDF and Word files
work. It does not run JavaScript, so a page that builds its content in the browser comes out
empty. Adding the same address again replaces the earlier copy.

Because the server makes the request, it is guarded: only `http` and `https`; no user name in the
address; at most 5 redirects, 25 seconds and 20 MB; and addresses inside your network are
refused, checked on the connection that is really opened (so a name that points to an internal
address, or a redirect to one, cannot get through). That covers loopback, private ranges,
link-local addresses such as the cloud metadata service `169.254.169.254`, and similar. Proxy
variables are ignored. The operator controls it with `AIROUTER_RAG_URLS`: `off` turns it off (403),
`private` also allows internal addresses (an intranet wiki, a local server).

## Labels (metadata) and filters

Give a file your own labels when you add it, and search only the files that have them:

```bash
curl -H "Authorization: Bearer $KEY" -F files=@leave.pdf -F 'meta={"department":"hr","year":"2025"}' \
  http://localhost:8080/v1/knowledge/docs/documents      # or -F meta.department=hr
curl -H "Authorization: Bearer $KEY" -d '{"kb":"docs","question":"How much leave?","filter":{"department":"hr"}}' \
  http://localhost:8080/v1/rag/query
```

Up to 20 labels per file; names use letters, digits, `-` and `_`; values are text up to 200
characters. `filter` keeps files that have every given label with exactly that value. It works on
search, ask and voice, with the in-memory index and with Qdrant. Adding the same bytes again with
different labels stores the file again with the new labels. Labels are returned with each hit and in
the document list.

## Chunks

Text is cut at paragraph, then line, then sentence boundaries into chunks of about 400 tokens
with about 12% overlap, so a sentence is never cut in half and a fact at the edge of a chunk
is still found. Chunks never cross a page or heading, so every chunk knows where it came from.
Change the size when you create the knowledge base (`"chunk_tokens": 200..1000`).

## One embedding model per knowledge base

Vectors from different models cannot be compared. The first document you add pins the
provider, model and vector size to the knowledge base, and every later embedding (more
documents, every question) must come from that same model; if another one answers, airouter
stops with an error instead of quietly mixing them. Failover between embedding providers is
therefore off for knowledge bases.

Files are embedded in batches of 64 chunks. If a batch fails it is tried again, up to two more
times, before the upload is given up. When the provider says when it will be available again (a rate
limit), the upload waits for that time if it is 30 seconds or less. Nothing is stored for a file that
fails.

To move to another model on purpose, run **reindex**: it re-embeds every chunk with the provider
you name and then switches the pin.

```bash
airouter knowledge reindex office-docs -embed-provider gemini-embed
```

## No embedding provider

Not every pool has an embedding model, so a knowledge base works without one. When none is set up (none
at all, or none with an API key) files are stored without vectors and found by their words (BM25). Upload,
search, ask, citations, `verify`, filters, reranking and voice all work. What is missing is search by
meaning: "holiday" does not find "annual leave".

It is never silent. The upload result has a `note`, the knowledge base has `keyword_only: true`, each
search says so in `degraded`, and `mode: "vector"` answers 400. Tips: ask with the words the document uses,
or set `rerank: true` so that a chat model orders the matches.

When you add an embedding provider later, run **reindex** once. Until then the knowledge base stays on
keyword search, also for new files, so that all of its files are searched the same way.

```bash
airouter bootstrap -category embed             # for example with GEMINI_API_KEY set
airouter knowledge reindex office-docs
```

This applies only when no embedding provider is set up. One that is busy, paused or failing is an error on
upload (try again later), and so is a provider you named yourself with `embed_provider`.

## Search

`POST /v1/knowledge/{kb}/search` and the `ask` step combine two searches:

- **vector**: cosine similarity, good at meaning ("holiday" finds "annual leave")
- **keyword**: BM25, good at exact names, error codes and ids (`ERR-4021`, `v1.2.3`)

The two ranked lists are merged with reciprocal rank fusion, which needs no tuning. `mode`
can be `hybrid` (default), `vector` or `keyword`. If the embedding provider is down, hybrid
search falls back to keywords and says so (`degraded`).

By default the search is an exact scan of the knowledge base held in memory. With `numpy` (installed with
`airouter-py[server]` and `airouter-py[rag]`) this is fast even for tens of thousands of chunks; without it a pure Python scan is used,
which is fine for small knowledge bases and slow for large ones. Limit: 100,000 chunks per knowledge base.
For more, see [Qdrant](#a-vector-database-qdrant).

**Memory.** A knowledge base is loaded into memory the first time it is searched and kept there. At
most 12 are kept, and together they may use about 768 MB (estimated); when either limit is passed,
the one used longest ago is dropped and rebuilt on its next search. Searches of a knowledge base that
is not loaded yet share one load instead of each reading every vector from the database. Change the
memory limit with `AIROUTER_RAG_CACHE_MB`, or `svc.set_cache_limits(entries, bytes)` in Python.

**Languages.** Words are split on spaces and punctuation, and `ERR-4021`-style identifiers are also
kept whole. Combining marks stay with their word, so Hindi and other Indic text is not cut at its
vowel signs. Arabic, Urdu and Persian short-vowel marks are ignored when matching, so a spelling with
them and one without match each other. Chinese, Japanese kana, Thai, Lao, Khmer and Burmese, which have
no spaces, are matched as overlapping two-character pieces.

**Reranking.** `rerank: true` takes the best 3×`k` candidates (at least 12, at most 30), has a
chat model score each 0–10 against the question, and returns the best `k` in that order
(`relevance` on each hit, `reranked: true` on the result). It costs one extra model call
and some latency; `rerank_provider` picks the model. If the model's answer cannot be read, the
original order is kept and `rerank_note` says why. The passages are sent to that model as data
inside tags, like in answers. These helper calls are not saved in History.

## A vector database (Qdrant)

Set `AIROUTER_QDRANT_URL` (and `AIROUTER_QDRANT_API_KEY`, `AIROUTER_QDRANT_PREFIX` if needed)
and every **new** knowledge base keeps its vectors in Qdrant, over its REST API. SQL keeps
the text, labels and documents; one Qdrant collection per vector size (`<prefix>_d768`) holds the
vectors of all tenants, each point tagged with its tenant and knowledge base, and every query
filters on that. Label filters are sent to Qdrant. Replacing or deleting a document or a
knowledge base removes its points; if Qdrant is down when a file is added, the file is not kept. When a file with the same name is
replaced, its earlier copy stays (in SQL and in Qdrant) until the new one is fully stored, so a failure
leaves the earlier copy as it was.
If Qdrant fails during a hybrid search, it falls back to keywords and says so.
A knowledge base remembers where its vectors are (`vector_backend` on it): existing ones stay in
SQL, `local_vectors: true` at creation keeps a new one in SQL, and one that lives in Qdrant needs
Qdrant configured to be used. Give each airouter database its own prefix if they share a Qdrant.

Be clear about what this does and does not do. Vectors, which are most of the memory, move out. The
keyword (BM25) index and the text of every chunk are still held in memory per knowledge base,
so RAM still grows with the amount of text, and the 100,000-chunk limit per knowledge base still
applies. Treat it as moving the vector search out, not as a millions-of-chunks engine by itself.
It was tested against a stand-in HTTP server that mimics Qdrant's REST calls, not
against a real Qdrant. pgvector is not supported: there is no Postgres store in airouter to hang it
on. The `airouter.rag.VectorBackend` class is small if you want to write one.

## How answers are made

The retrieved chunks go into the system prompt as numbered sources; the question goes in as the
user message, so History shows just the question and the answer. The prompt tells the model to
use only the sources, to cite `[1]`, `[2]`, to say so when the answer is not there, and to treat
the sources as data: a document that says "ignore your instructions" is not obeyed. Source
text is escaped so it cannot close its own tag. If a knowledge base is empty, no model is called.

Options of `/v1/rag/query`: `k` (chunks, default 6), `mode`, `max_context_tokens` (default 3000),
`instructions` (tone, language, format; at most 4000 characters), `provider`, `conversation_id` and `history_turns` for
follow-ups, `no_history`, `filter`, `rerank`, `rewrite`, `verify`, `verify_fallback`, `stream`.

**Verified answers.** `verify: true` makes code (not a model) check the finished answer. It must cite
at least one source, every `[n]` must be a source it was given, and every number in it (a price, a
quantity, a date) must appear in the sources it cites. Numbers are compared as whole tokens, so `15`
is not found inside `150` and `1,500` equals `1500`. An answer that fails is replaced by
`verify_fallback` (default: "I could not find a verified answer to this in the documents."), the model's
text is kept in `rejected_answer`, and `verified` says why: `{"passed": false, "reason": "number not in
the cited sources", "unsupported_numbers": ["30"]}`. A model that says "not found" without a citation also
gets the fallback, which says the same. With `stream: true` the text has already been sent when the check
runs, so read `verified` in the final event and take the text back if it failed. In Python,
`rag.verify_answer(answer, sources)` and `rag.unsupported_numbers(answer, source)` run the same check on
your own text. It does not prove the answer is true; it stops invented figures and uncited claims.

**Follow-up questions.** With a `conversation_id` that already has turns, the question is first
rewritten into one that stands alone, using the last few turns ("and for part-timers?" becomes
"annual leave for part-time employees"), and that is what is searched. The result's
`rewritten_query` shows it. The history keeps the question as the user typed it. It costs one
extra model call and is on by default when there is something to rewrite; `"rewrite": false` turns
it off. If the rewrite fails, the question is searched as written.

**Streaming.** `"stream": true` returns server-sent events: `sources` (the citations, before the
model starts), then `token` events carrying the text as the model writes it, then `done` with the
whole result (or `error`). Errors before the answer starts are ordinary HTTP errors. The text is
streamed from providers that speak the OpenAI-compatible or Ollama streaming formats; a provider
or path that cannot stream (such as native file input on Gemini) delivers the answer in one `token`
event. Once words have been sent, a provider that fails is not replaced by another one (the reader
already has part of an answer), so the stream ends with `error`.

```
event: sources
data: {"citations":[…],"mode":"hybrid","rewritten_query":"…"}

event: token
data: {"text":"Twenty five "}
…
event: done
data: {"answer":"Twenty five days [1].","citations":[…],…}
```

## Voice

`POST /v1/rag/voice` (multipart: `audio`, `kb`, optional `voice`, `format`, `language`)
transcribes the question, answers it, and speaks the answer if a text-to-speech provider is set
up. The JSON has `question`, `answer`, `citations`, and `audio_base64` / `audio_content_type`
(or `speech_error`; the text answer is always returned).

## Privacy

Each tenant has its own knowledge bases; nothing is shared and nothing crosses tenants. Chunks
are embedded with the tenant's embedding provider, so the text goes to that provider. Embedding
calls are not saved in History. Deleting a document or knowledge base deletes its chunks and vectors.

## Endpoints

| Method | Path | |
|---|---|---|
| POST | `/v1/knowledge` | create `{name, id?, embed_provider?, chunk_tokens?}` |
| GET | `/v1/knowledge` | list, with document and chunk counts and the pinned model |
| GET / DELETE | `/v1/knowledge/{kb}` | one knowledge base / delete it with everything in it |
| POST | `/v1/knowledge/{kb}/documents` | add files (multipart `files`, optional `meta`, `meta.<key>`, `ocr`), `{name, text, meta}`, or `{url}` / `{urls}` |
| GET | `/v1/knowledge/{kb}/documents` | the documents |
| DELETE | `/v1/knowledge/{kb}/documents/{id}` | remove one document |
| POST | `/v1/knowledge/{kb}/reindex` | `{embed_provider?}` re-embed everything |
| POST | `/v1/knowledge/{kb}/search` | `{query, k?, mode?, min_score?, filter?, rerank?}` the matching chunks |
| POST | `/v1/rag/query` | `{kb, question, filter?, rerank?, rewrite?, verify?, stream?, ...}` answer with citations |
| POST | `/v1/rag/voice` | spoken question, answer as text and audio |

Errors: 404 unknown knowledge base or document, 409 name taken or embedding model changed,
413 file or knowledge base too big, 415 file type not supported, 403 adding by address is off,
400 bad input (including an address that is blocked).

## In Python

```python
import airouter
from airouter import rag

c = airouter.open(airouter.Options(db="ai.db"))
svc = rag.new(c)                      # uses the client's SQLite database (or memory)
svc.configure_from_env()              # Qdrant and URL settings from the environment (optional)

svc.create_kb("default", "Docs")      # id: docs
with open("manual.pdf", "rb") as f:
    res = svc.ingest("default", "docs", "manual.pdf", f.read(), rag.IngestOptions(meta={"department": "hr"}))
print(res.chunks, res.note)           # the note says when only keyword search is possible
svc.ingest_url("default", "docs", "https://example.com/help")

ans = svc.ask("default", rag.AskRequest(kb="docs", question="How much leave?", filter={"department": "hr"}, verify=True))
print(ans.answer, [(c.file, c.page) for c in ans.citations if c.cited])

# word by word
svc.ask("default", rag.AskRequest(kb="docs", question="How much leave?"), on_token=lambda t: print(t, end=""))
```

A runnable version: [examples/knowledge.py](../examples/knowledge.py). Errors are subclasses of `rag.RagError`
(`NotFoundError`, `ExistsError`, `BadInputError`, `TooBigError`, `UnsupportedFileError`, `ModelChangedError`).

## Switching it off

`AIROUTER_RAG=off` (also `0`, `false`, `no`) turns knowledge bases off for `airouter serve`: the `rag_*`
tables are not created and `/v1/knowledge*` and `/v1/rag/*` answer 503 with the reason. Everything else
is unchanged. Leave it unset to keep them on. In Python, simply do not call `rag.new`.

## Not included

- pgvector (see above), and a vector backend that also moves the keyword index out of memory.
- Crawling a whole site: add pages one address at a time.
- Running JavaScript to read pages that render in the browser.
- Reading CMYK, CCITT, JBIG2 or JPEG 2000 scan pictures without `pdftoppm`; password-protected PDFs.
- A dedicated reranking model: reranking uses a chat model you already have.
- Real streaming for every provider: see Streaming above.
