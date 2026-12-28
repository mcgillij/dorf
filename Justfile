# Build / run tasks for the DORF Godot desktop pet.
# The bot stack lives in client/ (see client/Justfile).

set shell := ["bash", "-uc"]
set positional-arguments

# Must match export_presets.cfg preset.0.name
preset := "Linux"
export_path := "dist/dorf.x86_64"

# List all tasks
@default:
    just --list

# Export the desktop pet headlessly to ./dist (preset "Linux").
# Needs the dorf api stack up (cd client && just up) to be useful.
@export:
    mkdir -p dist
    godot --headless --export-release {{preset}} {{export_path}}
    @echo "exported: {{export_path}} (+ console wrapper dorf.sh)"

# Remove build artifacts; `just export` regenerates everything.
@clean:
    rm -rf dist
    @echo "cleaned dist/"

# Run the exported pet directly
@run binary="dist/dorf.x86_64":
    chmod +x {{binary}}
    {{binary}}

# Build the Android debug APK and copy it to ./dist/dorf.apk.
@apk:
    (cd android-app && ./gradlew :app:assembleDebug)
    mkdir -p dist
    cp android-app/app/build/outputs/apk/debug/dorf.apk dist/dorf.apk
    @echo "built: dist/dorf.apk"

# --- stack delegation (the pet needs the dorf api on :8100) -----------------

# Start the whole stack (LM Studio model + redis/whisper containers, worker, bot, api),
# wait for the endpoints, and print the status of every component.
# Pass a component selector or --apps-only as needed, e.g. `just up bot`.
@up *args:
    python3 scripts/preflight.py validate
    (cd client && poetry run python -m scripts.manage_stack start "$@")
    just ready
    just status

# Alias for `just up`.
@start *args:
    just up "$@"

# Stop everything, including the redis and whisper containers.
# Use `just down --apps-only` to keep Redis and Whisper running.
@down *args:
    (cd client && poetry run python -m scripts.manage_stack stop "$@")

# Alias for `just down`.
@stop *args:
    just down "$@"

# Full restart: stop and start every selected service, then show status.
# Both root and client `just restart` now use the same full-stack semantics;
# pass --apps-only to restart only the app processes.
@restart *args:
    (cd client && poetry run python -m scripts.manage_stack restart "$@")
    just ready
    just status

# Component status (model, redis, whisper, bot, worker, api).
# Exits non-zero when something is unhealthy. Optional selectors:
# all/apps/bot/worker/api/model/redis/whisper.
@status *args:
    (cd client && poetry run python -m scripts.manage_stack status "$@")

# Wait for the API's Redis check and configured Whisper endpoint.
@ready timeout="30":
    cd client && poetry run python -m scripts.check_stack --ready {{quote(timeout)}}

# Sanity-check the stack (redis/whisper/model/bot/worker/api)
@check:
    cd client && just check

# --- setup, verification, and data ------------------------------------------

# Install Poetry deps and initialize .env files (no Docker/model download).
@setup:
    (cd client && poetry install)
    (cd api && poetry install)
    python3 scripts/preflight.py init-env
    @echo "Next: fill in Discord tokens and channel IDs in client/.env,"
    @echo "then run 'just model' in client/, 'just up', and 'just check'."

# Create missing .env files and fill empty shared secrets without clobbering.
@init-env:
    python3 scripts/preflight.py init-env

# Validate .env files, permissions, required keys, and shared-secret parity.
@validate-env:
    python3 scripts/preflight.py validate

# Check local prerequisites and environment files.
@doctor:
    python3 scripts/preflight.py check

# Alias for `just doctor`.
@preflight:
    python3 scripts/preflight.py check

# Run client, API (with coverage thresholds), and root script tests.
@test:
    bash scripts/verify.sh client-test api-test script-test

# Run only the client pytest suite with coverage.
@test-client:
    bash scripts/verify.sh client-test

# Run only the API pytest suite with coverage.
@test-api:
    bash scripts/verify.sh api-test

# Run the headless Godot smoke and desktop pet regression.
@test-godot:
    bash scripts/verify.sh godot

# Run Android preflight tests, JVM/Robolectric tests, lint, and debug APK.
@test-android:
    bash scripts/verify.sh android

# Run client/API/e2e suites that use disposable Docker Redis containers.
@test-e2e:
    bash scripts/verify.sh client-redis-test api-redis-test e2e-redis-test

# Lint client, API, root scripts/tests, shell scripts, version and dependency drift.
@lint:
    bash scripts/verify.sh client-lint

# Check root VERSION against pyproject, contract, Godot, and Android metadata.
@version-check:
    python3 scripts/version.py check

# Check Python bounds, pins, shared dependency bounds, and Poetry lock drift.
@deps-check:
    python3 scripts/deps_check.py

# Offline secret scan over git-tracked files (see .security-scan-allowlist).
@security-scan:
    python3 scripts/security_scan.py

# Run the configured pre-commit hooks over all files.
@pre-commit:
    pre-commit run --all-files

# Run the full verification suite (Android runs when ANDROID_HOME is set).
@verify:
    bash scripts/verify.sh all

# Back up SQLite/Chroma and Redis; empty dir writes backups/dorf-<timestamp>.
@backup dir="":
    python3 scripts/backup.py backup {{quote(dir)}}

# Restore a backup directory into client/ (prompts on a terminal).
@restore dir:
    python3 scripts/backup.py restore {{quote(dir)}}

# Run the dorf API with auto-reload on :8100.
@api-watch:
    cd api && poetry run uvicorn main:app --host 127.0.0.1 --port 8100 --reload

# Run the in-memory mock API (no Discord/Redis/LM Studio) on :8100.
@mock-api:
    cd api && poetry run uvicorn mock_app:app --host 127.0.0.1 --port 8100 --reload

# Tail logs for the running stack; detects systemd user units vs manage_stack.
# Usage: just logs [all|apps|bot|worker|api|redis|whisper] [--lines N] [--since VALUE]
@logs *args:
    (cd client && poetry run python -m scripts.manage_stack logs "$@")
