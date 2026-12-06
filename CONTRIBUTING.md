# Contributing

Thanks for helping! This project aims to stay **API-compatible with the Go original**
([mrmhthegreat/airouter](https://github.com/mrmhthegreat/airouter)): same HTTP endpoints and JSON shapes, same CLI flags,
same SQLite schema. If you change behavior, check what the Go version does first.

## Set up

```bash
git clone https://github.com/mrmhthegreat/airouter-py && cd airouter-py
python -m venv .venv && source .venv/bin/activate
make install          # pip install -e ".[server,pdf,dev]"
make ui-deps          # optional: jsdom, for the web UI smoke test (needs Node 18+)
make test             # the suite runs against a mock provider: no API keys, no network
```

## Everyday commands

| Command | What it does |
|---------|--------------|
| `make test` / `make cover` | Tests, with or without a coverage report |
| `make lint` / `make fmt` | Ruff (config in `pyproject.toml`) |
| `make docs` | Rebuild `docs/index.html` and `docs/openapi.json` after editing `docs/openapi.yaml` or the CLI list in `docs/tools/build_docs.py` |
| `make build` | Build and check the sdist and wheel |

## Writing tests

`tests/conftest.py` has a scriptable OpenAI-compatible mock provider (`mock`, `mock2` fixtures) and a `make_router`
factory. Look at `tests/test_history_and_cap.py` or `tests/test_embed.py` for the pattern: add a provider pointing at
the mock, call the router, assert on what the mock received. Real provider calls never belong in tests.

## Pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/) for the PR title (`feat:`, `fix:`, `docs:`, `chore:`).
- `make test` and `make lint` must pass; CI also checks that the generated docs are up to date.
- Update `CHANGELOG.md` under **Unreleased** for anything a user can notice.
- Changed an endpoint or flag? Update `docs/openapi.yaml`, `docs/tools/build_docs.py` (CLI list) and the matching guide.
  A test fails if a documented endpoint is not served.
- Do not add features that create multiple accounts to multiply a free quota.

## Project layout

```
airouter/
  types.py            data shapes (Request, Response, Tenant, HistoryEntry, ...)
  store.py            Store interface, MemoryStore, SQLStore (shared schema with Go), EncryptedStore
  router.py           the Router: candidates, generate, failover loop, cap gate
  router_history.py   saving history, conversation context
  attach.py, attach_encode.py, caps.py   attachments, wire formats, model capabilities
  speak.py, transcribe.py, embed.py, voices.py, elevenlabs.py, convert.py
  server.py, server_ext.py   HTTP API (Starlette); blocking router calls run in worker threads
  cli.py, cli_ext.py  command line
  web/index.html      the web UI
docs/                 guides, openapi.yaml, generated site
tests/                pytest suite; tests/ui drives the web UI in jsdom
```

## Releasing

Maintainers: see [docs/RELEASING.md](docs/RELEASING.md).
