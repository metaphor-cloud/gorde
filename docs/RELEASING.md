# Releasing

- Version lives in `src/gorde/_version.py` and `pyproject.toml`; keep them equal.
- `uv run pytest` green, including the engine suites (they skip when a server is absent, so run
  them on a host with the engines).
- Tag `vX.Y.Z`, push. `.github/workflows/release.yml` then, in order:
  1. refuses the tag unless it matches both declared versions
     (`scripts/check_release_version.py`), then runs ruff, mypy and the suite on the tagged tree (Python 3.15; `ci.yml` covers 3.12-3.15);
  2. `uv build`, and publishes the sdist and wheel to PyPI via trusted publishing;
  3. builds `ghcr.io/metaphor-cloud/gorde` for amd64 and arm64 from `Dockerfile`, with an SBOM
     and a signed provenance attestation;
  4. creates the GitHub Release with the sdist and wheel attached.
- A prerelease tag (`v1.2.3rc1`, `v1.2.3b1`, `v1.2.3.dev1`) is marked prerelease on GitHub and
  does not move the `latest` image tag. `.postN` counts as stable.
- Supported Pythons move together: `requires-python` and the classifiers in `pyproject.toml`
  (ruff `target-version` and mypy `python_version` follow the minimum), the `ci.yml` matrix, and
  the newest version in `.python-version`, `release.yml` and the `Dockerfile` base image.
- The manifest `schema_version` changes only when a field's meaning changes. Adding optional
  fields is not a schema change. A newer manifest than the running gorde is a hard refusal, so
  bump gorde on every restore host before the backup hosts.

## One-time setup

- PyPI: a trusted publisher on the `gorde` project - owner `metaphor-cloud`, repository `gorde`,
  workflow `release.yml`, environment `pypi`. No API token is stored anywhere.
- GitHub: an environment named `pypi` (protection rules optional; add reviewers to gate
  publishing). The image push and the release use the built-in `GITHUB_TOKEN`.
- The first push of `ghcr.io/metaphor-cloud/gorde` creates a private package; make it public in
  the org's package settings if the image is meant to be pullable anonymously.
