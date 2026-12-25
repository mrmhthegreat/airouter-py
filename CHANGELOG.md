# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.3.0] - 2026-12-25

### Added
- **Knowledge bases (RAG)**: add PDFs, Word files, HTML, Markdown, text or web pages and get answers that cite them.
  Search by meaning and by words, labels and filters, reranking, follow-up questions, answers checked in code
  (`verify`), streaming, voice questions, OCR for scanned PDFs, and Qdrant as an optional vector store.
  `airouter.rag`, `airouter knowledge ...`, `/v1/knowledge*`, `/v1/rag/*` and a Knowledge tab in the web UI. See `docs/RAG.md`.
- Knowledge bases work **without an embedding provider**: files are found by their words, and `reindex` adds search by
  meaning once a provider is set up.
- **Long chats**: `context_mode="summary"` and `context_chars`; `conversation_summary`, `summarize_conversation` and
  `fork_conversation`, also over HTTP and in the web chat.
- **Streaming in the library**: `Request(on_token=...)` passes the text on as the model writes it.
- The `airouter` command loads `.env` from the current directory (`AIROUTER_ENV_FILE` to change or turn it off).
- Admin API and web UI: add catalog models to the shared pool with a pasted key, edit limits of shared models.
- Web UI: answers with headings, lists, tables and code blocks with a copy button, masked keys, phone layout.
- Editors and type checkers now see every router method on `airouter.Client`. `airouter.open()` works without arguments.
- Examples for knowledge bases.

### Security
- `GET /v1/usage` showed tenants the last characters of the operator's provider keys and the upstream address of shared
  models. Both are now left out unless the admin token is used.
- A tenant's daily cap could be missed for hours each day when the tenant and a provider were on different dates.
  The cap is now counted per day of the tenant. Counting starts fresh on the day of the upgrade.
- PDFs read with `pypdf` are read in a separate process with a time limit.
- A service (OpenAI, Gemini, Groq, ElevenLabs, OpenRouter) is recognised by the host in the base URL. Before, any address
  that contained the name was treated as that service.

### Changed
- `pypdf` is installed with the package, so PDFs work without poppler. The `pdf` extra is empty and kept for compatibility.
- `numpy` is part of the `server` extra (and the new `rag` extra); it makes search in large knowledge bases fast.

### Fixed
- Pauses saved in the database were read in local time, so they were wrong by the UTC offset of the machine.
- Gemini transcription called addresses that do not exist, and the upload of attachments to Gemini failed.
- Speech and transcription models with a small token limit were held to about one request a minute.
- With several requests in progress on one model, token counts were written to the wrong request.
- Replacing a key had no effect while the old environment variable was set; saving a provider ignored its capabilities.
- GPT-6 models refused requests with a `temperature`; it is no longer sent to them, as with OpenAI's other reasoning models.
- `Retry-After` sent as a date is followed for speech, transcription, embeddings and Gemini attachments too.
- `POST /v1/transcribe` answers `413` for recordings over 32 MB instead of cutting them short.
- Requests with no model set up answer `503`, invalid JSON and unknown time zones `400`, instead of `500`.
- A provider answer that is cut off halfway is treated as an outage, not as a bad answer.
- Browser apps on another origin can use `PATCH` endpoints and the conversation headers.

## 0.2.0 - 2026-12-06

Not published on PyPI on its own; everything here is part of 0.3.0.

### Added
- **History and conversations**: every request and its result can be saved (prompt, answer, provider,
  model, tokens, latency, failed attempts). `conversation_id`, `history_turns` (conversation memory),
  search, cursor paging, per-request / per-tenant / global opt-out, retention. `airouter history ...`,
  `/v1/history`, `/v1/conversations`, `Router.list_history` and friends. See `docs/HISTORY.md`.
- **Attachments**: images, PDFs, audio, text and Word `.docx` files on `generate`, multipart uploads and
  OpenAI content parts. Files go natively to models that can take them (`vision`, `pdf`, `audio`) and are
  read as text for the rest. Model capabilities: manual, discovered (Ollama, OpenRouter), built-in preset
  (Gemini) or guessed; a model that refuses a file is remembered for six hours and the next one is tried.
  Gemini's own `generateContent` API is used for inline files. See `docs/ATTACHMENTS.md`.
- **Embeddings**: `Router.embed` and `POST /v1/embeddings` with failover, batching, order preservation
  and `dimensions` enforcement. See `docs/EMBEDDINGS.md`.
- **ElevenLabs**: text to speech (mp3/opus/wav/pcm, voice settings, per-request model), speech to text
  (Scribe), voice listing by id or name, **voice cloning with a consent gate**, per-tenant voice privacy,
  operator-shared voices, `airouter voice list|clone|share|unshare|rm`. See `docs/ELEVENLABS.md`.
- **Pool-only caps**: a tenant's daily cap can count only answers from the shared pool, so its own keys
  keep working after the cap. `PATCH /v1/tenants/{id}`, `airouter tenant cap`.
- `GET /v1/overview` and `Router.tenant_overview`: cap, usage and live provider state in one call.
- **Web admin UI** (chat with file attachments, History, models with
  capabilities, usage, admin). A jsdom smoke test drives it against the Python server.
- New documentation: `API.md`, `CLI.md`, `ATTACHMENTS.md`, `HISTORY.md`,
  `ELEVENLABS.md`, `EMBEDDINGS.md`, `HOSTING.md`, `openapi.yaml`, Swagger UI, and a generated
  docs site (`python docs/tools/build_docs.py`).
- CLI: `airouter version`; `ask -f FILE -conversation -history N -no-history -attach-mode`; `speak -model
  -stability -similarity -style -speed -max-wait`; `provider caps|discover` and `provider add -caps`;
  `me caps|discover|history|conversations` and `me update -history`; `serve -no-history -history-retention`;
  `-pool-only=false` / `-history=false`.
- Per-request `max_wait`, `X-Conversation-ID` / `X-AIRouter-No-History` headers, `X-AIRouter-ID` response header.
- Repository: CI matrix (Python 3.10 to 3.13) with coverage, ruff, docs-freshness and wheel checks,
  a Docker image with a smoke test, issue forms, PR template, Dependabot, Conventional-Commit PR titles,
  `CHANGELOG.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SUPPORT.md`, `py.typed`, `Makefile`, `Dockerfile`.

### Changed
- **History is on by default in the CLI and server** and off in the Python library.
  Turn it off with `AIROUTER_HISTORY=off` or `serve -no-history`. Existing databases are upgraded in place.
- `GET /v1/presets` uses the field names `Kind`, `BaseURL`, ....
- SQLite runs in **WAL mode with a 5 s busy timeout**: several processes can share one database file
  (a 4-process test is in the suite; it fails with "database is locked" without this change).
- Speak and transcribe failures now record `status` and `kind` on each attempt, like chat.
- OpenAI requests use `max_completion_tokens`, and OpenAI's reasoning models no longer get a `temperature`
  (they answer HTTP 400 to it).
- Gemini TTS audio (raw PCM) is wrapped in a WAV header; Groq is asked for WAV and converted afterwards.

### Fixed
- **A provider that was down crashed the request instead of failing over.** Connection refused, a dropped
  connection or any non-HTTP failure raised `AttributeError: module 'requests' has no attribute
  'ChunkedEncodingError'` inside the failure classifier. This broke the core promise of the project for chat,
  speech, transcription and embeddings alike; regression tests now cover each.
- **Blocking calls froze the whole server**: the async handlers called the blocking router directly, so one
  slow provider request stalled every other request, including the web UI. They now run in worker threads.
- `airouter serve -addr :8080` (the default) crashed with an unpacking error.
- `speak` with empty text raised `NameError` instead of a 400 (`BadRequestError` was never imported).
- When every TTS/STT provider failed, the caller was told providers were "limited" instead of why they failed.
- The caller's `Message` objects were modified when a system prompt was folded into the user turn or a JSON
  hint was added, corrupting later failover attempts.
- `/v1/me/*` reported invalid input (for example a custom URL a tenant may not use) as HTTP 500. It is now 400,
  with 404 and 401 where they belong.
- `POST /v1/me/providers` ignored `api_key_env`, `caps`, `json_mode` and `system_role`; they now reach the router,
  which applies the tenant rules.
- `docs/API.md` described an unrelated project; it is replaced by the real API reference.

## [0.1.2]

- Previous release: chat, TTS and STT with failover, tenants, encrypted keys, OpenAI-compatible API, CLI, web UI.

[Unreleased]: https://github.com/mrmhthegreat/airouter-py/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/mrmhthegreat/airouter-py/compare/v0.1.2...v0.3.0
[0.1.2]: https://github.com/mrmhthegreat/airouter-py/releases/tag/v0.1.2
