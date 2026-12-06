# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-12-06

Feature parity with the Go original ([github.com/mrmhthegreat/airouter](https://github.com/mrmhthegreat/airouter)):
same HTTP API (all 48 operations of `docs/openapi.yaml`), same web UI, same SQLite schema, same CLI flags.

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
- The Go project's **web admin UI**, unchanged (chat with file attachments, History, models with
  capabilities, usage, admin). A jsdom smoke test drives it against the Python server.
- `docs/` rebuilt from the Go docs and adapted for Python: `API.md`, `CLI.md`, `ATTACHMENTS.md`, `HISTORY.md`,
  `ELEVENLABS.md`, `EMBEDDINGS.md`, `HOSTING.md`, `RELEASING.md`, `openapi.yaml`, Swagger UI, and a generated
  docs site (`python docs/tools/build_docs.py`).
- CLI: `airouter version`; `ask -f FILE -conversation -history N -no-history -attach-mode`; `speak -model
  -stability -similarity -style -speed -max-wait`; `provider caps|discover` and `provider add -caps`;
  `me caps|discover|history|conversations` and `me update -history`; `serve -no-history -history-retention`;
  Go-style `-pool-only=false` / `-history=false`.
- Per-request `max_wait`, `X-Conversation-ID` / `X-AIRouter-No-History` headers, `X-AIRouter-ID` response header.
- Repository: CI matrix (Python 3.10 to 3.13) with coverage, ruff, docs-freshness and wheel checks,
  a Docker image with a smoke test, issue forms, PR template, Dependabot, Conventional-Commit PR titles,
  `CHANGELOG.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SUPPORT.md`, `py.typed`, `Makefile`, `Dockerfile`.

### Changed
- **History is on by default in the CLI and server** (as in the Go version) and off in the Python library.
  Turn it off with `AIROUTER_HISTORY=off` or `serve -no-history`. Existing databases are upgraded in place.
- `GET /v1/presets` now uses the same field names as the Go server (`Kind`, `BaseURL`, ...).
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
  with 404 and 401 where they belong, like the Go server.
- `POST /v1/me/providers` ignored `api_key_env`, `caps`, `json_mode` and `system_role`; they now reach the router,
  which applies the tenant rules.
- `docs/API.md` described an unrelated project; it is replaced by the real API reference.

## [0.1.2]

- Previous release: chat, TTS and STT with failover, tenants, encrypted keys, OpenAI-compatible API, CLI, web UI.

[Unreleased]: https://github.com/mrmhthegreat/airouter-py/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/mrmhthegreat/airouter-py/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/mrmhthegreat/airouter-py/releases/tag/v0.1.2
