# History: saved prompts and responses

With history on, airouter saves every request and its result in the database (the same SQLite file): the prompt, the answer, **which provider and model answered**, tokens, time taken, the providers that failed first, and the files attached (name, type, size, fingerprint only).

```bash
airouter history list                            # newest first
airouter history list -conversation support-42 -q refund
airouter history show h_18ec41542e902f2014720a53
airouter history conversations
```

## When it is on

| Where | Default |
|-------|---------|
| `airouter serve`, and the CLI (`ask`, `speak`, `transcribe`) | **On.** Turn off with `AIROUTER_HISTORY=off` or `serve -no-history`. |
| The Python library (`airouter.open`, `router.new`) | **Off.** Turn on with `airouter.Options(history=airouter.HistoryOptions(enabled=True))`. |

It is a privacy decision: prompts and answers can contain personal data. Tell your users, set a retention, and use the opt-outs below.

## What is saved, and what is not

| Request | Saved | Not saved |
|---------|-------|-----------|
| Chat (`generate`, `/v1/chat/completions`) | system prompt, every message, the answer, provider, model, tokens, latency, failed attempts, `conversation_id`, `metadata`, attachment metadata | **file contents**, API keys |
| Speech (`speak`) | the text, voice, format, audio size | the audio |
| Transcription | file name and size, the transcript | the audio |
| Embeddings | number of texts and characters, vector size | the texts, the vectors |

Prompts and answers longer than 256 KiB (each) are cut and the entry is marked `truncated`; the caller still gets the full answer. Failed requests are saved too (status `error`, with the reason and each provider's failure), so you can see what went wrong.

Saving never breaks a request: if the database cannot be written, the answer is still returned and the problem is logged.

## Conversations

Give requests a `conversation_id` to group them (any text up to your app, for example a chat or ticket id). Then:

- `GET /v1/conversations` lists them, each with a `title` (its first prompt, cut to 80 characters). `GET /v1/conversations/{id}` returns the whole conversation, oldest turn first, with full prompts and answers. `DELETE /v1/conversations/{id}` removes it. `GET /v1/history?conversation_id=...` gives the same turns as a filtered, paged list.
- **`history_turns`** brings the last N turns back as context, from saved history:

```bash
curl -s localhost:8080/v1/generate -H "Authorization: Bearer air_..." \
  -d '{"prompt":"And what day is that?","conversation_id":"support-42","history_turns":5}'
```

```bash
airouter ask -conversation support-42 -history 5 "And what day is that?"
```

The saved entry of the new request keeps only what you sent, so history does not grow with every turn. Only successful turns with an answer are replayed, newest 60,000 characters at most; files from earlier turns are not sent again (the model is told their names). `history_turns` needs history to be on and a `conversation_id`, otherwise it answers `400`.

The conversation id can also come in the header `X-Conversation-ID` on any endpoint.

## Opting out

| Level | How |
|-------|-----|
| One request | `"no_history": true`, `X-AIRouter-No-History: 1`, `airouter ask -no-history` |
| A tenant | the tenant: `PATCH /v1/me {"history": false}` or `airouter me update -history off`; the operator: `PATCH /v1/tenants/{id} {"history": false}` or `airouter tenant cap NAME -no-history` |
| Everything | `AIROUTER_HISTORY=off`, `serve -no-history`, or leave the library option off |

Opting out stops **new** saving; existing entries stay until deleted.

## Deleting and retention

```bash
airouter history rm ID                    # one entry
airouter history rm -conversation c1      # a conversation
airouter history rm -before 2026-01-01    # older than a date
airouter history rm -all                  # everything of the tenant
airouter history purge -older-than 90d    # operator: every tenant
```

An empty delete is refused, so a mistake can never wipe everything. **Retention**: `AIROUTER_HISTORY_RETENTION=90d` or `serve -history-retention 90d` deletes entries older than that (checked at most once an hour, when a new entry is saved). Over HTTP: `DELETE /v1/history/{id}`, `DELETE /v1/history?conversation_id=...|before=...|all=true`, `POST /v1/history/purge` (admin token).

## Reading it over HTTP

`GET /v1/history` with `kind`, `provider`, `model`, `conversation_id`, `status`, `since`, `until`, `q` (text search), `limit` (max 200) and `cursor`. A list returns **previews** (prompts and answers cut to 500 characters, no messages) unless you add `full=1`; `GET /v1/history/{id}` always returns the whole entry. Every chat, speech, transcription and embedding response has an `id` (and the header `X-AIRouter-ID`) that you can look up.

Each tenant sees **only its own** entries (tests prove one tenant cannot read, list or delete another's, even with the same conversation id). The operator can act as a tenant with `X-Tenant-ID`. Text search uses SQLite `LIKE`: case-insensitive for ASCII only, `%` and `_` are treated as plain characters.

## In Python

```python
import airouter

c = airouter.open(airouter.Options(
    db="app.db",
    history=airouter.HistoryOptions(enabled=True, retention=90 * 86400),  # seconds; 0 = keep until deleted
))
resp = c.generate(airouter.Request(tenant_id="shop42", prompt="Hi", conversation_id="c1", metadata={"user": "42"}))
entry = c.get_history("shop42", resp.id)
entries, next_cursor = c.list_history(airouter.HistoryQuery(tenant_id="shop42", conversation_id="c1", limit=50))
```

## Notes

- Several processes sharing one database file work (see [EMBEDDING.md](EMBEDDED_USAGE.md)); each writes its own entries.
- A busy server writes one row per request. Set a retention.
- The `history` table is created automatically, and databases from older versions are upgraded when opened.
