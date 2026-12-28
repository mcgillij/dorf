# Contributing to DORF

DORF is licensed under the [MIT License](LICENSE). This guide covers the
local loop, lint hooks, tests, environment setup, security checks, and release
conventions. For runtime details see [docs/architecture.md](docs/architecture.md),
[docs/environment.md](docs/environment.md), and [docs/runbook.md](docs/runbook.md).

## Set up

Use Python 3.13.11, Poetry 2.2.1, `just`, Docker Compose, FFmpeg, PortAudio
headers, and Godot 4.8. `just setup` installs both Poetry projects and creates
missing `.env` files with generated shared secrets (`just init-env` alone only
fills missing `.env` files).

```sh
pipx install poetry==2.2.1
just setup
# Fill Discord tokens and channel IDs in client/.env; see docs/environment.md
just validate-env
just doctor
```

Never commit `.env` files, tokens, passwords, keys, APKs, or keystores. Keep
Redis/API settings in sync between `client/.env` and `api/.env`; `just
validate-env` checks permissions, required keys, and parity. `just
deps-check` verifies shared Python bounds and lock consistency, and `just
version-check` verifies metadata matches the root `VERSION` file.

## Pre-commit hooks

Install the hooks once from the repository root:

```sh
pipx install pre-commit   # or: python3 -m pip install --user pre-commit
pre-commit install
pre-commit run --all-files
```

The root `.pre-commit-config.yaml` runs Ruff (with `--fix`) on client, API,
root scripts, and tests, a local `bash -n` hook for shell scripts, the version
metadata check, and the dependency drift check. `client/.pre-commit-config.yaml`
mirrors the hooks for checkouts that invoke pre-commit from `client/`. Hooks do
not rewrite formatting beyond Ruff's safe fixes; a full `ruff format` pass is
intentionally not configured.

## Local checks

Run the same wrappers CI uses:

```sh
just lint          # Ruff (client/API/root), bash -n, optional shellcheck, version + deps checks
just test          # client + API pytest (with coverage) and root script tests
just test-client   # client pytest suite only (with coverage)
just test-api      # API pytest suite only (with coverage)
just verify        # all of the above plus Godot; Android when ANDROID_HOME is set
just deps-check    # dependency pins / shared bounds / lock drift
just version-check # VERSION vs pyproject/contract/Godot/Android metadata
just doctor        # environment + prerequisites + launcher/systemd log command
```

## UI development without the full stack

For desktop or Android UI work, `just mock-api` runs `api/mock_app.py` on
`127.0.0.1:8100` with pure in-memory state: deterministic echo replies, fake
request stages/queue positions, quick-check cards and links, cancellation,
history, valid generated WAV speech, and SSE events. It needs no Discord
credentials, Redis/Docker, or LM Studio and never contacts external services.
Use `just api-watch` for the real API with uvicorn auto-reload on the same
port; the desktop pet and Android app can point at either server. Logs for
the real stack come from `just logs [component] [--lines N] [--since VALUE]`,
which detects launcher vs systemd user units automatically.

Targeted commands:

```sh
bash scripts/verify.sh client-lint
bash scripts/verify.sh client-test
bash scripts/verify.sh api-test
bash scripts/verify.sh script-test
bash scripts/verify.sh godot
bash scripts/verify.sh android
bash scripts/verify.sh e2e-redis-test
just test-client      # same as verify.sh client-test
just test-api         # same as verify.sh api-test
just test-godot       # same as verify.sh godot
just test-android     # same as verify.sh android
just test-e2e         # all disposable-Redis suites (client/API/end-to-end)
python3 scripts/version.py check
python3 scripts/deps_check.py
python3 scripts/security_scan.py
```

`just lint` requires Ruff and Python from the client Poetry environment; shell
scripts always run through `bash -n`. Optional linters are skipped with a
message when unavailable locally: `shellcheck` checks shell style/errors when
installed, and if `gdlint` (gdtoolkit), `ktlint`, or `detekt` are on `PATH`
they can be run as optional extra checks (CI installs `shellcheck` and runs it
with `-S error`). Missing optional tools are never a hard failure.

Coverage is configured in both `pyproject.toml` files with `fail_under`
thresholds (`client` and `api`), and CI uploads `client/coverage.xml` and
`api/coverage.xml`. Keep new behavior covered by regression tests; run
`poetry check --lock` in both projects after changing dependencies.

## Security checks

`python3 scripts/security_scan.py` scans git-tracked files for private keys,
credential patterns, and tracked secret files. Add deliberate fixture paths or
globs to `.security-scan-allowlist` (or append `security-scan: allow` to a
line) instead of disabling the scanner. CI runs the scanner and runs
non-blocking `pip-audit` reports on both Poetry environments; low-severity
findings are reported in artifacts until triaged. Optional Trivy filesystem
scanning is documented and gated by `vars.ENABLE_TRIVY`.

Run the same dependency audit locally (needs network access):

```sh
(cd client && poetry run python -m pip install pip-audit && poetry run pip-audit)
(cd api && poetry run python -m pip install pip-audit && poetry run pip-audit)
# Optional full filesystem scan when Trivy is installed:
trivy fs --severity HIGH,CRITICAL .
```

## Versioning and releases

`VERSION` at the repository root is the single source of truth. Metadata
targets are synchronized by `python3 scripts/version.py sync` and checked by
`python3 scripts/version.py check` (client/API pyprojects, shared contract API
version, Android `versionName`/`versionCode`, Godot `config/version`). To
prepare a release, update `VERSION` and `CHANGELOG.md`, run `version.py sync`
and the full checks, then tag `v<version>`. Pushing a matching `v*` tag runs
`.github/workflows/release.yml`, which validates the tag, builds the Linux
Godot export and Android APK, and publishes a GitHub release with generated
notes. The Android release artifact is a debug-signed build until release
signing secrets are added.

## Pull requests and data safety

Keep changes scoped, preserve existing roadmap/review fixes, and update docs
and tests together. Never point tests at live Redis, Discord, or production
databases; use the fakeredis fixtures, `scripts/run-redis-tests.sh`, or
`scripts/run-e2e-redis-tests.sh` (disposable containers). The end-to-end job
needs both Poetry environments installed; set `DORF_E2E_API_PYTHON` and
`DORF_E2E_CLIENT_PYTHON` when their interpreters are outside `api/.venv` and
`client/.venv`. Exercise schema migrations on copies, keep rollback backups,
and follow [docs/upgrade.md](docs/upgrade.md) for queue or migration changes.
