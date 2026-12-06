# Attachments: images, PDFs, audio and documents

You can send files with a chat request. airouter only picks models that can take them, converts PDFs and documents to text for models that cannot read them natively, and tells you what happened to every file.

```bash
airouter ask -f photo.png "What is in this picture?"
airouter ask -f report.pdf -f data.csv "Summarize the report and check it against the data"
```

```bash
curl -s http://localhost:8080/v1/generate -H "Authorization: Bearer air_..." \
  -F prompt="Summarize these" -F files=@report.pdf -F files=@photo.png
```

## What you can attach

| Kind | Examples | A model needs | A model without it |
|------|----------|---------------|--------------------|
| **image** | png, jpeg, gif, webp | capability `vision` | not used: request goes to a model that has it, or fails with a clear error |
| **pdf** | any PDF | capability `pdf` (reads the file itself) | the PDF is converted to **text** (needs `pdftotext`, see below) |
| **audio** | wav, mp3 (ogg, flac, m4a are converted to mp3 with `ffmpeg`) | capability `audio` | not used (audio is never "read as text"; use `/v1/transcribe` first) |
| **text** | txt, md, csv, json, xml, html, code, a Word `.docx` | nothing | always read as text, **any model can take it** |

airouter looks at the **bytes**, not the file name or the MIME type you send, so a renamed file is still detected correctly. Not supported (clear `400`): other zip-based files (xlsx, pptx, zip), other binary files, empty files, and **URLs** (airouter never downloads anything on your behalf; send the file itself).

Limits per request: 10 files, 20 MB per file, 40 MB in total, 48 MB for the whole request. Files go with the **last user message** (or attach them to a specific message with `messages[].attachments`). At most 200,000 characters per file and 400,000 in total are put into a prompt as text; longer text is cut and the response says so.

## How a model gets its capabilities

Every model has a set of capabilities: `vision`, `pdf`, `audio` (a model with none is text only). They come from four places, strongest first:

| Source | `caps_source` | How |
|--------|---------------|-----|
| **You set them** | `manual` | `airouter provider caps ID vision,pdf` (or `none`, or `auto` to hand control back). Never overwritten. |
| **The provider reports them** | `discovered` | Ollama (`/api/show`) and OpenRouter (the model list) can say what a model takes. airouter asks the first time an attachment needs it, saves the answer, and does not ask again. `airouter provider discover -all` does it for every model; `-force` replaces manual settings. |
| **A built-in guess** | `preset` | Gemini chat models (`gemini-*`, not embedding or speech models) are treated as taking images, PDFs and audio. Override with `provider caps ID none` if yours does not. |
| **A guess from the name** | `guessed` | When nothing above applies, airouter guesses from the model name: names like `gpt-4o`, `gpt-4.1`, `gpt-5`, `claude-3`, `*-vl`, `*vision*`, `llava`, `pixtral` or `gemma-3` are treated as taking images (and `*-audio`/`omni` models as taking audio). Embedding, speech and moderation models are never guessed. A wrong guess costs one refused request, then the model is skipped for that kind of file (see *It learns*). Set the real value with `provider caps ID ...` and it is never guessed again. |
| **It learns** | (not saved) | If a model that is *declared* to take a kind of file refuses it (HTTP 400 mentioning images, audio, PDFs, "not supported" ...), airouter remembers that for 6 hours, skips the model for that kind of file, and tries the next one. The model is **not** paused or counted as broken. |

Any other model is text only until you say otherwise. Model lineups change often (for example Groq's vision models), so airouter does not guess from names. **Check your provider's docs** and set it once:

```bash
airouter provider list                       # the CAPS column shows what each model is believed to take
airouter provider caps 7 vision              # Groq / OpenAI-compatible vision model
airouter provider caps 8 vision,pdf          # a model that also reads PDFs natively
airouter provider add -preset groq -model YOUR-VISION-MODEL -caps vision -key-stdin
airouter me caps 12 vision                   # a tenant, for its own model (HTTP: POST /v1/me/providers/12/caps)
```

For OpenAI-compatible providers, images go as `image_url`, PDFs as a `file` part, audio as `input_audio` (all as base64 data URIs). Declare `pdf` or `audio` only for providers that accept those parts (OpenAI does; OpenRouter models that report a `file` input do). Gemini is called through its own API for attachments (inline data), which takes images, PDFs and audio. Ollama takes images (base64) for vision models only.

## Which model is chosen

1. Models that cannot take the files are ruled out. Text and `.docx` files never rule anything out.
2. Of the rest, models that take **every file natively** come first; models that must read a PDF as text come after. Inside each group the usual priority order applies.
3. If a model refuses a file kind, the next one is tried (and remembered, see above).
4. If **nobody** can take the request you get `400 no_capable_model`, with `needs` (for example `["vision"]`) and `reasons` (why each model was ruled out), plus the command that fixes it.

`attach_mode` changes the rule for PDFs and documents: `native` never converts (only models that take the file itself), `text` converts even when the model could take the PDF natively (cheaper, but loses layout and pictures). Images and audio are always native.

## Reading PDFs and documents as text

- **PDF to text** uses poppler's `pdftotext`: install it on the server (`apt install poppler-utils`); the project's **Docker image already includes it** (`apk add poppler-utils`). Without it, PDFs go only to models with the `pdf` capability; otherwise the error says what to install. A **scanned PDF** (pictures of pages, no text layer) gives no text: the response says so in `note`, and you need a model with `pdf` or `vision`.
- **Word** (`.docx`) text is read directly (paragraphs, tabs, line breaks); tables become their cell text; no formatting, headers or images.
- Text files are decoded as UTF-8, falling back to Latin-1.
- The text is placed **before** your question, between `--- Attached file: name ---` markers.

## What you get back

Every response lists the files:

```json
{
  "text": "The report says ...",
  "provider": "gemini-gemini-2.5-flash", "model": "gemini-2.5-flash",
  "attachments": [
    { "filename": "report.pdf", "kind": "pdf",   "size": 48211, "sha256": "…", "handling": "native" },
    { "filename": "notes.md",   "kind": "text",  "size": 240,   "sha256": "…", "handling": "text", "chars": 238 },
    { "filename": "scan.pdf",   "kind": "pdf",   "size": 90000, "sha256": "…", "handling": "text", "chars": 0,
      "note": "no text found: this looks like a scanned PDF (images only). Use a model with the pdf or vision capability" }
  ]
}
```

`handling` is `native` (the model received the file), `text` (converted to text), or `skipped` (only in saved history of a failed request). Use it to tell the user "your PDF was read as text" or "this image could not be seen".

## Ways to send files

| Interface | How |
|-----------|-----|
| CLI | `airouter ask -f FILE ...` (repeat `-f`); the footer shows how each file was handled |
| `POST /v1/generate` (JSON) | `"attachments": [{"filename": "a.png", "data": "<base64>"}]` (`data` is base64) |
| `POST /v1/generate` (multipart) | fields `prompt`, `system`, ... and `files` repeated |
| `POST /v1/chat/completions` (OpenAI format) | content parts: `{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}`, `{"type":"file","file":{"filename":"a.pdf","file_data":"data:application/pdf;base64,..."}}`, `{"type":"input_audio","input_audio":{"data":"...","format":"wav"}}`. `http(s)` image URLs and `file_id` are refused. |
| Go | `types.Request{Attachments: []types.Attachment{{Filename: "a.png", Data: bytes}}}` |

```python
from openai import OpenAI
import base64
client = OpenAI(base_url="http://localhost:8080/v1", api_key="air_...")
b64 = base64.b64encode(open("photo.png", "rb").read()).decode()
r = client.chat.completions.create(model="auto", messages=[{"role": "user", "content": [
    {"type": "text", "text": "What is in this picture?"},
    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}])
print(r.choices[0].message.content, r.model_extra["airouter"]["attachments"])
```

## Cost, privacy and safety

- Images and PDFs use many tokens on the provider's side and count against its limits like any request. Free-tier limits change: check your provider.
- With history on, **file contents are never saved**, only name, type, size and a SHA-256 fingerprint (see [HISTORY.md](HISTORY.md)). Earlier turns brought back with `history_turns` do not include the files again.
- Files are sent to whichever model is chosen, including a provider outside your control. Do not attach what you may not send there.
- A hostile file cannot make airouter fetch URLs; `pdftotext` runs with a 30-second limit and an 8 MB output cap.

## Not done

Video and other media, `xlsx`/`pptx`, OCR of scanned PDFs, converting audio to text automatically for a text-only model, resizing large images, and discovering capabilities for providers that do not report them (Groq, Mistral, OpenAI): for these, set `provider caps` once.
