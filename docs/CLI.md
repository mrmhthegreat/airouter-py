# airouter CLI reference

```bash
pip install "airouter-py[server]"     # the `airouter` command; [server] adds `airouter serve`
pipx install "airouter-py[server]"    # or isolated, as a standalone tool
airouter <command> [flags]
```

`ffmpeg` on the PATH enables mp3/opus conversion; `pdftotext` (poppler-utils) reads unusual PDFs better.
From a checkout: `pip install -e ".[server,dev]"`.

## Contents

[Global options](#global-options) · [ask](#ask) · [history](#history) · [knowledge](#knowledge) · [speak](#speak) · [transcribe](#transcribe) · [voice](#voice) · [serve](#serve) · [bootstrap](#bootstrap) · [provider](#provider) · [tenant](#tenant) · [usage](#usage) · [presets](#presets) · [free-pool](#free-pool) · [ollama](#ollama) · [me](#me) · [Environment variables](#environment-variables) · [Exit codes](#exit-codes)

## Global options

For `ask`, `speak` and `transcribe` put flags **before** the text or file: `airouter ask -json "prompt"`. For commands that take an id or a name (`tenant`, `provider`, `voice`, `me`) flags work before **or after** it: `airouter tenant add acme -limit 2000` and `airouter tenant add -limit 2000 acme` both work.

| Option | Default | Description |
|--------|---------|-------------|
| `-db FILE` | `$AIROUTER_DB` or `./airouter.db` | SQLite database. Every command accepts it (except `me`, which uses HTTP). |
| `-h` | | Help for any command. |

The CLI, the HTTP server and the Python library share the same DB, so usage and pauses are shared. Do not run a CLI request while the server runs if you need exact counters (see "Limits" in the README).

Top-level help: `airouter help`.

---

## ask

Send a prompt. Reads from stdin if no prompt argument is given.

```
airouter ask [flags] PROMPT...
```

| Flag | Default | Description |
|------|---------|-------------|
| `-system TEXT` | | System prompt. |
| `-json` | false | Ask the model for JSON and print only that JSON (pretty-printed). |
| `-envelope` | false | Print the full response as JSON (`text, provider, model, tokens, latency_ms, attempts`). |
| `-text` | false | Raw text only, no footer. |
| `-provider NAME` | | Pin one provider by name. |
| `-strategy S` | `priority` | `priority` or `spread`. |
| `-max-tokens N` | 0 | Max output tokens. |
| `-tenant ID` | `default` | Use this tenant's quota and private models. |
| `-f FILE` | | **Attach a file** (repeat for several): image, PDF, audio, text or Word `.docx`. Only models that can take it are used; PDFs and documents are read as text by the others. The footer shows how each file was handled. See [ATTACHMENTS.md](ATTACHMENTS.md). |
| `-attach-mode M` | automatic | `native` (never convert files to text) or `text` (read PDFs and documents as text). |
| `-conversation ID` | | Group this request with others in the saved history. |
| `-history N` | `0` | Put the last N turns of `-conversation` (from saved history) in front of the prompt. |
| `-no-history` | false | Do not save this request. |

Output: if stdout is a terminal you get the text plus a footer on stderr (`[provider / model, N tokens, Xms]`). If stdout is piped you get raw text only.

```bash
airouter ask "Write one sentence about rain"
airouter ask -system "Be terse." "What is 2+2?"
airouter ask -json -system 'Reply as {"emotion":"..."} only.' "I failed my exam today"
echo "long text..." | airouter ask -envelope
airouter ask -provider groq-openai/gpt-oss-120b "Hello"
airouter ask -f photo.png "What is in this picture?"
airouter ask -f report.pdf -f data.csv "Summarize the report and check it against the data"
airouter ask -conversation support-42 -history 5 "And what day is that?"
```

## speak

Text to speech. Pass `-o FILE` to save (recommended: terminals cannot play raw WAV).

```
airouter speak [flags] TEXT
```

| Flag | Default | Description |
|------|---------|-------------|
| `-o FILE` | stdout | Write audio to this file. |
| `-voice V` | provider default | Voice id or **name**. `Kore` (Gemini), `tara` (Groq Orpheus English), `hassan` (Orpheus Arabic), or any ElevenLabs voice you can use, including your clones. |
| `-format F` | `wav` | `wav`, `mp3`, `opus` (mono Ogg/Opus for WhatsApp and Telegram voice notes) or `pcm`. ElevenLabs makes mp3/opus itself. For Groq and Gemini airouter converts with `ffmpeg`; without it you get WAV. |
| `-model M` | | ElevenLabs only: model for this request, e.g. `eleven_flash_v2_5`. |
| `-stability X` `-similarity X` `-style X` `-speed X` | | ElevenLabs only: voice tuning (stability, similarity, style 0..1; speed about 0.7..1.2). Omit to keep the voice's saved value. |
| `-max-wait D` | `0` | Wait up to this long (e.g. `5s`) for a briefly rate-limited provider. `0` = default. |
| `-language L` | | Language hint, e.g. `en`, `ar`. |
| `-provider NAME` | | Pin one TTS provider. |
| `-envelope` | false | Print metadata (provider, model, voice, size, latency) on stderr. |
| `-tenant ID` | `default` | |

Needs TTS models: `airouter bootstrap -category text,tts,stt`.

```bash
airouter speak -o hello.wav "Hello world"
airouter speak -o hello.wav -voice Kore -provider gemini-tts-gemini-3.8-flash-tts "Hello from Gemini"
airouter speak -o arabic.wav -voice hassan "مرحبا بالعالم"

# WhatsApp voice note (mono Ogg/Opus), ElevenLabs voice, tuned for this request
airouter speak -o note.ogg -format opus -voice Rachel -stability 0.4 -speed 1.05 "Your order is ready"
```

## voice

ElevenLabs voices: list them, clone one from recordings, delete one you cloned. Needs an ElevenLabs provider:

```bash
echo "$ELEVENLABS_API_KEY" | airouter provider add -preset elevenlabs -model eleven_multilingual_v2 -key-stdin
echo "$ELEVENLABS_API_KEY" | airouter provider add -preset elevenlabs -model scribe_v1 -category stt -key-stdin   # optional: speech to text
```

```
airouter voice list   [-search S] [-provider P] [-tenant ID] [-json]
airouter voice clone  -name NAME -consent [-desc D] [-label k=v ...] [-remove-noise] [-provider P] [-tenant ID] FILE...
airouter voice share  VOICE_ID        # operator: let every tenant use a voice you cloned
airouter voice unshare VOICE_ID       # make it private again
airouter voice rm     VOICE_ID [-tenant ID]
```

| Flag | Description |
|------|-------------|
| `-consent` | **Required for `clone`.** You confirm you have the speaker's permission (or the rights) to clone this voice. |
| `-name N` | Name of the new voice (max 100 characters). Use it afterwards as `speak -voice N`. |
| `-label k=v` | Repeatable, e.g. `-label gender=female -label accent=british`. |
| `-remove-noise` | Remove background noise from the samples (can make clean recordings worse). |
| `-search S` | (`list`) filter by name, description, category or label. |

```bash
airouter voice list -search female
airouter voice clone -name Ali -consent -label gender=male sample1.mp3 sample2.wav
airouter speak -voice ali -format mp3 -o hello.mp3 "Hello from my cloned voice"
airouter voice rm VOICE_ID
```

Cloning uses one ElevenLabs voice slot and needs a plan with Instant Voice Cloning. A clone lives in the account of the key that made it, and only the tenant that cloned it can see or use it. Details: [ELEVENLABS.md](ELEVENLABS.md).

## history

Saved requests and responses: prompts, answers, provider and model. **On by default** for the CLI and `serve` (`AIROUTER_HISTORY=off` turns it off). Details: [HISTORY.md](HISTORY.md).

```
airouter history list [-kind K] [-provider P] [-model M] [-conversation C] [-status ok|error] [-q TEXT] [-since DATE] [-until DATE] [-limit N] [-json]
airouter history show ID [-json]
airouter history rm ID... | -conversation C | -before DATE | -all
airouter history purge -older-than 90d          # every tenant (operator)
airouter history conversations [-limit N]
```

Add `-tenant ID` to act as a tenant. `rm` with no filter does nothing and says so. `show` prints the messages, the answer (or the error), attachments and failed attempts.

```bash
airouter history list -q refund -since 2026-11-01
airouter history show h_18ec41542e902f2014720a53
airouter history rm -conversation support-42
```

## knowledge

Your documents as a searchable knowledge base; models answer from them with citations. Guide: [RAG.md](RAG.md).

```bash
airouter knowledge create "Office docs"                 # id: office-docs
airouter knowledge add office-docs manual.pdf faq.md    # PDF, DOCX, HTML, Markdown, text
airouter knowledge add office-docs https://example.com/help -meta department=hr   # a web page, with a label
airouter knowledge add office-docs scan.pdf -ocr tesseract                         # read a scanned PDF
airouter knowledge docs office-docs
airouter knowledge search office-docs "error ERR-4021"  # the matching chunks
airouter knowledge ask office-docs "How many days of leave do I get?" [-conversation c1] [-filter department=hr] [-rerank]
airouter knowledge reindex office-docs -embed-provider gemini-embed   # move to another embedding model, or add one
airouter knowledge rm office-docs [DOC_ID]              # a document, or the whole knowledge base
```

Flags: `-tenant ID`, `-k N` (chunks), `-mode hybrid|vector|keyword`, `-provider P` (chat), `-json`,
`-meta key=value` (add; repeatable), `-filter key=value` (search, ask; repeatable), `-rerank`,
`-no-rewrite` (ask: do not rewrite follow-ups; with `-conversation` they are rewritten by default),
`-no-stream` (ask: wait for the whole answer instead of printing it as it is written),
`-ocr tesseract|vision|off`, `-ocr-lang`, `-local-vectors` (create). `AIROUTER_QDRANT_URL` and
`AIROUTER_RAG_URLS` apply to the CLI too. Without an embedding provider the files are searched by their words
([how](RAG.md#no-embedding-provider)).

## transcribe

Audio file to text. Prints the transcript to stdout.

```
airouter transcribe [flags] AUDIO_FILE
```

| Flag | Description |
|------|-------------|
| `-language L` | ISO-639-1 hint, e.g. `en`. |
| `-prompt TEXT` | Spelling/style hint (about 224 tokens max). |
| `-provider NAME` | Pin one STT provider. |
| `-envelope` | Print metadata (provider, model, language, latency) on stderr. |
| `-tenant ID` | |

```bash
airouter transcribe recording.mp3
airouter transcribe -language en -provider groq-whisper-large-v3-turbo recording.wav
```

## serve

Run the HTTP API, OpenAI-compatible API and web UI.

```
airouter serve [flags]
```

| Flag | Default | Description |
|------|---------|-------------|
| `-addr ADDR` | `:8080` | Listen address. |
| `-cors ORIGINS` | `$AIROUTER_CORS` (off) | Allowed browser origins, comma-separated, or `*`. Needed when a website calls your server. |
| `-allow-tenant-urls` | off (`AIROUTER_ALLOW_TENANT_URLS=1`) | Let tenants add models with **any** base URL. Only if you trust all tenants. |
| `-block-tenant-ollama` | off | Do not let tenants use this server's Ollama. |
| `-max-tenant-models N` | 100 | Most models one tenant may add. |
| `-history` | on (`AIROUTER_HISTORY=off` for off) | Save every request and response in the database. `-history=false` turns it off. A note is printed at start when it is on. |
| `-history-retention D` | `$AIROUTER_HISTORY_RETENTION` (keep) | Delete saved history older than this, e.g. `90d`. |

```bash
export AIROUTER_ADMIN_TOKEN=change-me
export AIROUTER_SECRET=$(openssl rand -hex 32)
airouter serve -addr :8080 -cors https://myname.github.io
```

Web UI: `http://localhost:8080/`. OpenAI base URL: `http://localhost:8080/v1`. Run **one** server process per database.

## bootstrap

Seed the DB from the curated free-pool catalog. Entries whose key env var is missing are skipped with a message.

```
airouter bootstrap [flags]
```

| Flag | Default | Description |
|------|---------|-------------|
| `-category C` | `text` | `text`, `tts`, `stt`, `embed`, a comma list like `text,tts,stt`, or `all`. |
| `-preset NAME` | all | Only this preset (e.g. `groq`). Respects `-category`. |
| `-overwrite` | false | Update existing same-name entries in place. |
| `-store-keys` | false | Copy keys found in env vars into the encrypted DB; afterwards the env vars are not needed. |
| `-tenant ID` | | Import the models as **private** to this tenant. |

```bash
export GROQ_API_KEY=gsk_... GEMINI_API_KEY=...
airouter bootstrap
airouter bootstrap -category text,tts,stt
airouter bootstrap -preset groq -overwrite
airouter bootstrap -store-keys
airouter bootstrap -tenant acme
```

## provider

Manage models. Subcommands: `add`, `list`, `rm`, `enable`, `disable`, `reset`, `set-key`, `limits`, `import`.

### provider add

```
airouter provider add -preset NAME -model ID [flags]
```

| Flag | Description |
|------|-------------|
| `-preset NAME` | `groq, gemini, gemma, gemini-tts, elevenlabs, openrouter, mistral, zai, sambanova, huggingface, ollama, ollama-remote, openai` |
| `-model ID` | **Required.** Exact model id from the provider console. |
| `-name NAME` | Unique name (default `preset-model`). |
| `-kind K` | `openai` or `ollama`. |
| `-base-url URL` | API base URL (needed for custom providers). |
| `-key-env VAR` | Env var holding the key. |
| `-key KEY` | Key to store encrypted (appears in shell history, prefer `-key-stdin`). |
| `-key-stdin` | Read the key from stdin. |
| `-tenant ID` | Restrict to one tenant (default: shared by all). |
| `-tz ZONE` | IANA zone of the daily reset, e.g. `America/Los_Angeles`. |
| `-category C` | `text` (default), `tts`, `stt`, `embed` (embeddings). |
| `-priority N` | Lower is tried first. |
| `-rpm N` `-rpd N` `-tpm N` | Requests/min, requests/day, tokens/min. `0` = no local cap. |
| `-ash N` `-asd N` | Audio seconds per hour / day (TTS and STT). |
| `-workers N` | Max concurrent requests. |
| `-used-today N` | Requests already used today. |
| `-no-json-mode` | Model rejects `response_format` (e.g. Gemma). |
| `-no-system-role` | Model rejects system messages (e.g. Gemma). |
| `-caps LIST` | What the model takes besides text: `vision`, `pdf`, `audio` (comma list). Empty = automatic. See [ATTACHMENTS.md](ATTACHMENTS.md). |

```bash
airouter provider add -preset groq -model openai/gpt-oss-120b -rpm 30 -rpd 1000 -tpm 8000 -priority 10
echo "$GROQ_API_KEY" | airouter provider add -preset groq -model openai/gpt-oss-20b -key-stdin
airouter provider add -preset ollama -model llama3:8b -priority 90
airouter provider add -preset gemini -model gemini-3.5-flash-lite -rpd 500 -used-today 496
airouter provider add -preset groq -model canopylabs/orpheus-v1-english -category tts -rpm 10 -rpd 100
```

### Other provider subcommands

| Command | What it does |
|---------|--------------|
| `provider list [-tenant ID]` | Live table: ID, OWNER, CAT, NAME, MODEL, STATE, KEY, USED/RPD, RPM, TPM, AUDIO SEC, RESETS IN, TZ. |
| `provider rm ID [-tenant ID]` | Delete. |
| `provider enable ID` / `disable ID` | Turn on / off. |
| `provider reset ID` | Lift a pause (after fixing a key or model id). |
| `provider set-key ID [-key KEY]` | Replace the key (asks on the terminal if `-key` omitted). Lifts any pause. |
| `provider limits ID [-rpm N] [-rpd N] [-tpm N] [-workers N] [-priority N]` | Change limits of a model, shared or tenant-owned. |
| `provider import [-tenant ID] FILE.json` | Import from a JSON file. |
| `provider caps ID [vision,pdf\|auto\|none]` | Show or set what a model takes besides text. `auto` goes back to automatic (built-in guess or discovery), `none` = text only. |
| `provider discover ID` / `discover -all [-force]` | Ask the provider what the model can take (Ollama and OpenRouter can answer). A manual setting is kept unless `-force`. |

Import file format:

```json
{"providers": [
  {"preset": "groq",   "model": "openai/gpt-oss-20b", "api_key": "gsk_...", "rpm": 30, "rpd": 1000},
  {"preset": "gemini", "model": "gemini-2.5-flash",   "api_key": "AIza...", "rpm": 10},
  {"preset": "ollama", "model": "gemma3:4b"}
]}
```

## tenant

```
airouter tenant add NAME [-limit N] [-pool-only] [-tz ZONE]   # prints the API key ONCE
airouter tenant cap NAME [-limit N] [-pool-only[=false]] [-disable | -enable]   # change a tenant later
airouter tenant list
airouter tenant rotate NAME                                    # new key; old one stops working
```

| Flag | Default | Description |
|------|---------|-------------|
| `-limit N` | 0 | Tenant daily request cap (0 = unlimited). |
| `-pool-only` | false | The cap counts **only answers from the shared pool**. Answers from the tenant's own keys are free and still work after the cap is reached. Use `-pool-only=false` with `tenant cap` to turn it off. |
| `-disable` / `-enable` | | (`cap`) turn the tenant off or on. |
| `-history=false` | on | Do not save this tenant's requests and responses (`add` and `cap`). |

`tenant cap` changes only what you pass: `tenant cap acme -limit 500` keeps the pool-only setting as it was. `tenant list` shows each tenant's cap type (`all requests` or `pool only`) and state.
| `-tz ZONE` | `UTC` | Tenant timezone (its day boundary). |

## usage

```
airouter usage [-tenant ID] [-day YYYY-MM-DD]
```

Shows requests, tokens, errors per provider, how many all tenants used (the quota is shared), the daily limit and when it resets.

## presets

`airouter presets` lists built-in provider presets (connection defaults).

## free-pool

```
airouter free-pool [-category X] [-json]
```

| Flag | Default | Description |
|------|---------|-------------|
| `-category C` | `all` | `text, tts, stt, embed, all` (comma list allowed). |
| `-json` | false | JSON instead of a table. |

## ollama

```
airouter ollama list                           # models installed on the local Ollama
airouter ollama add [-tenant ID] MODEL...      # add as shared (or private to a tenant)
```

## me

Self-service for **one user, over HTTP** with their own key. It never opens the local DB, so it works from any machine.

```
airouter me [-url URL] [-key KEY] <command> [args]
```

| Flag (before the command) | Default |
|------|---------|
| `-url` | `$AIROUTER_URL` or `http://localhost:8080` |
| `-key` | `$AIROUTER_KEY` |

| Command | Description |
|---------|-------------|
| `whoami` | Who am I. |
| `list` | My models (plus shared ones, read-only). |
| `catalog [-preset NAME]` | Providers and models I can pick from. |
| `add -preset P -model M [-key-stdin] [-rpm N -rpd N -tpm N -workers N]` | Add one model. |
| `pick -preset P [-key-stdin] MODEL...` | Add several catalog models with one key. |
| `ollama [add MODEL...]` | List the server's Ollama models, or add some. |
| `limits ID [-rpm N -rpd N -tpm N -workers N -priority N]` | Change limits. |
| `caps ID vision,pdf\|auto\|none` / `discover ID` | What my model takes besides text; ask the provider. |
| `history [-conversation C -q TEXT -kind K -limit N]` / `history show ID` / `history rm ID` / `conversations` | My saved requests and responses. |
| `set-key ID [-key-stdin]` | Replace a model's key. |
| `enable ID` / `disable ID` / `reset ID` / `rm ID` | Manage a model. |
| `import FILE.json` / `export` | JSON file in / out (export has no keys). |
| `usage [-day YYYY-MM-DD]` | My usage. |
| `update [-name X] [-tz Z] [-history on\|off]` | My profile; `-history off` stops saving my requests and responses. |
| `rotate-key` | New API key (old one stops working). |

```bash
export AIROUTER_URL=https://my-airouter.example.com
export AIROUTER_KEY=air_...
airouter me catalog
echo "$GROQ_API_KEY" | airouter me pick -preset groq -key-stdin openai/gpt-oss-20b openai/gpt-oss-120b
airouter me limits 7 -rpm 20 -rpd 500
airouter me update -name Alice -tz Asia/Karachi
```

---

## Environment variables

| Variable | Used by | Description |
|----------|---------|-------------|
| `AIROUTER_DB` | all | DB path (default `./airouter.db`). |
| `AIROUTER_SECRET` | all | Master secret that encrypts provider keys (AES-256-GCM). If unset, a `0600` file `<db>.key` is created. **Back it up separately from the DB.** |
| `AIROUTER_ADMIN_TOKEN` | `serve` | Enables admin endpoints. Unset = admin API disabled. |
| `AIROUTER_CORS` | `serve` | Default for `-cors`. |
| `AIROUTER_ALLOW_TENANT_URLS` | `serve` | `1` = same as `-allow-tenant-urls`. |
| `AIROUTER_HISTORY` | CLI, `serve` | `off` / `0` / `false` turns history saving off (default: on). |
| `AIROUTER_HISTORY_RETENTION` | CLI, `serve` | Delete saved history older than this, e.g. `90d`, `2w`, `36h`. |
| `AIROUTER_URL`, `AIROUTER_KEY` | `me` | Server URL and tenant key. |
| `AIROUTER_QDRANT_URL`, `AIROUTER_QDRANT_API_KEY`, `AIROUTER_QDRANT_PREFIX` | `knowledge`, `serve` | Keep the vectors of new knowledge bases in a Qdrant server. See [RAG.md](RAG.md#a-vector-database-qdrant). |
| `AIROUTER_ENV_FILE` | all commands | File of `NAME=value` lines to load at start (default: `.env` in the current directory, if it exists). `off` loads none. A named file must exist. Variables already set in the environment are kept; `PATH`, `HOME`, `LD_*` and similar names are ignored. Only the `airouter` command does this, never the Python library. |
| `AIROUTER_RAG` | `serve` | `off` / `0` / `false` / `no` turns knowledge bases off (default: on). See [RAG.md](RAG.md#switching-it-off). |
| `AIROUTER_RAG_CACHE_MB` | `knowledge`, `serve` | Memory the knowledge-base search cache may use (default 768). |
| `AIROUTER_RAG_URLS` | `knowledge`, `serve` | `off` turns off adding web pages by address; `private` also allows addresses inside your network. |
| `GROQ_API_KEY`, `GEMINI_API_KEY`, `ELEVENLABS_API_KEY`, `OPENROUTER_API_KEY`, `ZAI_API_KEY`, `MISTRAL_API_KEY`, `SAMBANOVA_API_KEY`, `OPENAI_API_KEY`, `HF_TOKEN` | `bootstrap`, providers | Provider keys (optional if stored in the DB). |
| `OLLAMA_HOST` | Ollama | Ollama endpoint (default `http://localhost:11434`). |

## Exit codes

`0` success. `1` an error (message on stderr; router errors list which providers failed and when to retry). `2` unknown command or no command (prints help).
