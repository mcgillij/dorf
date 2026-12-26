#!/usr/bin/env bash
# Root verification tasks for DORF. Run from any working directory.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/verify.sh [task ...]

Tasks:
  client-lint        ruff check on client, API, and root scripts
  client-test        client pytest suite
  client-redis-test  client disposable Redis integration tests
  api-test           API pytest suite
  api-redis-test     API disposable Redis integration tests
  script-test        root scripts unittest suite
  godot              Godot version/import/smoke and desktop pet regression
  android            Android preflight tests, Gradle tests, lint, and APK
  lint               alias for client-lint
  all                client-lint, client-test, api-test, script-test, godot,
                     plus android when ANDROID_HOME is set

With no task, runs `all`. Multiple tasks run in order and stop on failure.
EOF
}

task_client_lint() {
  (
    cd "$repo_root/client"
    poetry run ruff check bot/ whisper_worker.py derfbot.py tests/ \
      scripts/check_stack.py scripts/manage_stack.py scripts/install_services.py \
      scripts/capture_log.py ../api/main.py ../api/tests ../scripts
  )
}

task_client_test() {
  (cd "$repo_root/client" && poetry run python -m pytest tests/ -q)
}

task_client_redis_test() {
  (cd "$repo_root/client" && poetry run bash ../scripts/run-redis-tests.sh)
}

task_api_test() {
  (cd "$repo_root/api" && poetry run python -m pytest tests/ -q)
}

task_api_redis_test() {
  (cd "$repo_root/api" && poetry run bash ../scripts/run-redis-tests.sh)
}

task_script_test() {
  (cd "$repo_root" && python3 -m unittest discover -s tests -p 'test_*.py')
}

task_godot() {
  local godot="${GODOT_BIN:-godot}"
  if ! command -v "$godot" >/dev/null 2>&1 && [[ ! -x "$godot" ]]; then
    echo "verify: Godot binary not found: $godot" >&2
    return 1
  fi

  local project="$repo_root/project.godot"
  local declared actual version_output
  declared="$(sed -nE 's/^config\/features=PackedStringArray\("([0-9]+\.[0-9]+)".*/\1/p' "$project" | head -n 1)"
  if [[ -z "$declared" ]]; then
    echo "verify: could not read config/features major.minor from project.godot" >&2
    return 1
  fi
  if ! version_output="$("$godot" --version 2>&1)"; then
    echo "verify: failed to run $godot --version" >&2
    return 1
  fi
  actual="$(printf '%s\n' "$version_output" | sed -nE 's/^([0-9]+\.[0-9]+).*/\1/p' | head -n 1)"
  if [[ -z "$actual" ]]; then
    echo "verify: could not parse Godot version from: $version_output" >&2
    return 1
  fi
  if [[ "$declared" != "$actual" ]]; then
    echo "verify: project.godot targets Godot $declared but $godot is $actual" >&2
    return 1
  fi

  local tmp xdg_data import_log run_log status=0
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/dorf-godot-verify.XXXXXX")"
  xdg_data="$tmp/godot-data"
  import_log="$tmp/godot-import.log"
  run_log="$tmp/godot-run.log"
  mkdir -p "$xdg_data/godot/app_userdata/DORF/objectdb_snapshots"

  XDG_DATA_HOME="$xdg_data" "$godot" --headless --path "$repo_root" --import \
    2>&1 | tee "$import_log" || status=$?
  if [[ "$status" -ne 0 ]]; then
    rm -rf "$tmp"
    return "$status"
  fi

  status=0
  XDG_DATA_HOME="$xdg_data" "$godot" --headless --path "$repo_root" --quit-after 5 \
    2>&1 | tee "$run_log" || status=$?
  if [[ "$status" -ne 0 ]]; then
    rm -rf "$tmp"
    return "$status"
  fi

  if grep -Eq '^(SCRIPT ERROR|ERROR):' "$import_log" "$run_log"; then
    echo "verify: Godot reported script or engine errors" >&2
    rm -rf "$tmp"
    return 1
  fi

  status=0
  (cd "$repo_root" && XDG_DATA_HOME="$xdg_data" \
    python3 tests/test_desktop_pet.py --godot "$godot") || status=$?
  rm -rf "$tmp"
  return "$status"
}

task_android() {
  (cd "$repo_root/android-app" && python3 -m unittest discover -s tests)
  (
    cd "$repo_root/android-app"
    ./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
  )
}

task_all() {
  task_client_lint
  task_client_test
  task_api_test
  task_script_test
  task_godot
  if [[ -n "${ANDROID_HOME:-}" ]]; then
    task_android
  else
    echo "verify: skipping android (ANDROID_HOME is not set)"
  fi
}

if [[ $# -eq 0 ]]; then
  set -- all
fi

for task in "$@"; do
  case "$task" in
    client-lint | lint) task_client_lint ;;
    client-test) task_client_test ;;
    client-redis-test) task_client_redis_test ;;
    api-test) task_api_test ;;
    api-redis-test) task_api_redis_test ;;
    script-test) task_script_test ;;
    godot) task_godot ;;
    android) task_android ;;
    all) task_all ;;
    -h | --help | help)
      usage
      exit 0
      ;;
    *)
      echo "verify: unknown task: $task" >&2
      usage >&2
      exit 2
      ;;
  esac
done
