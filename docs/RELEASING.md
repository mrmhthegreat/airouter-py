# Releasing

Releases are automated: pushing a `v*` tag runs `.github/workflows/publish.yml`, which verifies, builds and publishes to
PyPI with **trusted publishing** (no API token), then creates a GitHub Release.

## Checklist

1. `main` is green (CI and Security workflows).
2. Bump `version` in `pyproject.toml` **and** `__version__` in `airouter/__init__.py`.
3. In `CHANGELOG.md`, rename **Unreleased** to the new version with today's date, add a fresh empty **Unreleased**
   section, and update the compare links at the bottom.
4. Commit: `git commit -am "chore: release v0.3.0"` and push to `main`.
5. Tag and push:
   ```bash
   git tag -a v0.3.0 -m "v0.3.0"
   git push origin v0.3.0
   ```
6. Watch **Actions → publish**. In order it:
   - **verify**: ruff, the test suite, tag equals `pyproject.toml` version, `CHANGELOG.md` has a section for it
   - **build-and-publish**: builds sdist and wheel, `twine check`, uploads to PyPI with sigstore attestations
     (safe to re-run: it skips a version that is already on PyPI)
   - **github-release**: creates the release with the wheel, sdist, `SHA256SUMS.txt` and the changelog section as notes

## Version numbers

Semantic Versioning. A breaking change to the Python API, HTTP API or CLI flags is a major version. A new
backwards-compatible feature is a minor version. Fixes are patch versions. While the version is `0.x`, minor releases
may include small breaking changes; they are listed under **Changed** in the changelog.

## One-time setup

- PyPI: do the first upload manually (`./publish.sh --prod`), then add this repository as a **Trusted Publisher** at
  <https://pypi.org/manage/project/airouter-py/settings/publishing/> (workflow `publish.yml`, environment `pypi`).
- GitHub: create the `pypi` environment (Settings → Environments).
- Settings → Branches: protect `main` and require the **CI** checks (Lint, Tests, Docker) and **PR title**.
- Settings → Code security: enable Dependabot alerts, secret scanning and private vulnerability reporting.
- Settings → Pages → Source: **GitHub Actions** (used by `pages.yml` to publish `docs/`).

## Verify a download

```bash
pip download airouter-py==0.3.0 --no-deps
sha256sum -c SHA256SUMS.txt --ignore-missing      # from the GitHub Release
```
