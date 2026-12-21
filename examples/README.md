# Examples

Set at least one provider key first, for example `export GROQ_API_KEY=gsk_...`.

| File | What it shows |
|------|---------------|
| [chat.py](chat.py) | The shortest program: one prompt, automatic failover |
| [embedded.py](embedded.py) | The library in full: JSON mode, pinning, status, usage, in-memory store |
| [knowledge.py](knowledge.py) | Answers from your own files, with sources; works without an embedding provider |
| [knowledge_http.py](knowledge_http.py) | The same over HTTP against `airouter serve`, with streaming |
| [audio.py](audio.py) | Text to speech and speech to text |
| [serve.py](serve.py) | Start the server from your own program |
| [mount_in_existing_app.py](mount_in_existing_app.py) | Mount the API and web UI inside a FastAPI app |
