# Embeddings (for vector search)

```python
import airouter

c = airouter.open(airouter.Options(db="app.db"))
resp = c.embed(airouter.EmbedRequest(
    tenant_id="shop42",
    texts=chunks,                       # up to 2000 per call, no empty strings
    provider="gemini-gemini-embedding-001",   # pin ONE model (the provider name)
    dimensions=768,                     # enforce the size of your index
))
# store resp.model and resp.dimensions with the index
vectors = resp.vectors                  # list[list[float]], same order as `texts`
```

Add a model with category `embed`: `airouter bootstrap -category embed`, or
`airouter provider add -preset gemini -model gemini-embedding-001 -category embed -key-stdin`.
The built-in catalog entry's limits (60/min, 1000/day) are a **conservative guess, not a verified
quote**: check Google AI Studio and adjust with `provider add -rpm ... -rpd ...`.
Over HTTP use `POST /v1/embeddings` (OpenAI format, see [API.md](API.md#post-v1embeddings)).

**Read this before building search on it.** Vectors from different models, or of different sizes,
cannot be compared with each other. airouter's failover can switch models when one hits its daily
limit, and then new queries would be matched against an index built with another model, silently
giving wrong results. Protect yourself:

1. Configure **one** embedding model, or pin it with `provider` (or `model` over HTTP).
2. Always set `dimensions`. A provider that answers with another size is skipped (without being
   paused), and you get a clear error instead of bad vectors.
3. Store `resp.model` and `resp.dimensions` with the index, and re-embed everything if you ever
   change the model.
4. `gemini-embedding-001` returns **3072** numbers by default (Google recommends 3072, 1536 or 768).
   Many vector indexes cannot index 3072: ask for 768 or 1536. If a provider ignores `dimensions`,
   the size check rejects its answer and you see it immediately.

## How a call behaves

- A long list is sent in batches of 100 to the **same** provider; if any batch fails, the whole call
  moves to the next provider, so one call never mixes models.
- Vectors come back in input order (the `index` field of each item is honored).
- Token usage is estimated (about 4 characters per token) so per-minute token limits work.
- Empty texts raise `BadRequestError` before any provider is called.
- The tenant's daily cap and own-key rules apply exactly as for chat (see *Pool-only caps* in
  [EMBEDDED_USAGE.md](EMBEDDED_USAGE.md)).
- With history on, only counts are saved (number of texts and characters, vector size), never the
  texts or the vectors. See [HISTORY.md](HISTORY.md).
