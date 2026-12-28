#!/usr/bin/env bash
# Root verification tasks for DORF. Run from any working directory.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/verify.sh [task ...]

Tasks:
  client-lint        ruff check on client, API, root scripts/tests, and Android
                     preflight; bash -n on shell scripts; optional shellcheck
                     and optional gdtoolkit/ktlint/detekt when installed;
                     version metadata and dependency drift checks
  client-test        client pytest suite with coverage threshold/XML artifact
  client-redis-test  client disposable Redis integration tests
  api-test           API pytest suite with coverage threshold/XML artifact
  api-redis-test     API disposable Redis integration tests
  e2e-redis-test     end-to-end API + stub client workers on disposable Redis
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
      scripts/logs.py scripts/capture_log.py scripts/test_kokoro_tts.py \
      ../api/main.py ../api/mock_app.py ../api/contract.py ../api/media.py ../api/log_config.py \
      ../api/tests \
      ../scripts ../tests ../android-app/preflight.py ../android-app/tests
  )
  task_shell_lint
  task_version_check
  task_deps_check
  task_optional_extra_lint
}

task_shell_lint() {
  local -a shell_files=()
  local file
  while IFS= read -r file; do
    [[ -n "$file" ]] && shell_files+=("$repo_root/$file")
  done < <(git -C "$repo_root" ls-files '*.sh' 'client/startup' 'client/kill' 'client/restart')
  if [[ ${#shell_files[@]} -eq 0 ]]; then
    echo "verify: no tracked shell scripts found"
    return 0
  fi
  for file in "${shell_files[@]}"; do
    bash -n "$file"
  done
  echo "verify: bash -n passed for ${#shell_files[@]} shell script(s)"
  if command -v shellcheck >/dev/null 2>&1; then
    shellcheck -S error "${shell_files[@]}"
    echo "verify: shellcheck passed"
  else
    echo "verify: shellcheck not found; skipped optional shellcheck"
  fi
}

task_optional_extra_lint() {
  local output
  if command -v gdlint >/dev/null 2>&1; then
    if output="$(cd "$repo_root" && gdlint bot.gd animated_sprite_2d.gd EventBus.gd prefab tests/desktop_pet.gd 2>&1)"; then
      echo "verify: gdlint passed"
    else
      echo "verify: gdlint reported issues (optional; not blocking; run gdlint for details)"
    fi
  else
    echo "verify: gdlint not found; skipped optional GDScript lint"
  fi
  if command -v ktlint >/dev/null 2>&1; then
    if git -C "$repo_root" ls-files 'android-app/**/*.kt' | grep -q .; then
      if output="$(cd "$repo_root" && ktlint "android-app/app/src/**/*.kt" 2>&1)"; then
        echo "verify: ktlint passed"
      else
        echo "verify: ktlint reported issues (optional; not blocking; run ktlint for details)"
      fi
    fi
  else
    echo "verify: ktlint not found; skipped optional Kotlin lint"
  fi
  if command -v detekt >/dev/null 2>&1; then
    if git -C "$repo_root" ls-files 'android-app/**/*.kt' | grep -q .; then
      if output="$(cd "$repo_root" && detekt --input android-app/app/src 2>&1)"; then
        echo "verify: detekt passed"
      else
        echo "verify: detekt reported issues (optional; not blocking; run detekt for details)"
      fi
    fi
  else
    echo "verify: detekt not found; skipped optional Kotlin static analysis"
  fi
}

task_version_check() {
  python3 "$repo_root/scripts/version.py" --root "$repo_root" check
}

task_deps_check() {
  python3 "$repo_root/scripts/deps_check.py" --root "$repo_root"
}

task_client_test() {
  (cd "$repo_root/client" && poetry run python -m pytest tests/ -q \
    --cov --cov-report=term-missing --cov-report=xml:coverage.xml)
}

task_client_redis_test() {
  (cd "$repo_root/client" && poetry run bash ../scripts/run-redis-tests.sh)
}

task_api_test() {
  (cd "$repo_root/api" && poetry run python -m pytest tests/ -q \
    --cov --cov-report=term-missing --cov-report=xml:coverage.xml)
}

task_api_redis_test() {
  (cd "$repo_root/api" && poetry run bash ../scripts/run-redis-tests.sh)
}

task_e2e_redis_test() {
  bash "$repo_root/scripts/run-e2e-redis-tests.sh"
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
    shell-lint) task_shell_lint ;;
    version-check) task_version_check ;;
    deps-check) task_deps_check ;;
    client-test) task_client_test ;;
    client-redis-test) task_client_redis_test ;;
    api-test) task_api_test ;;
    api-redis-test) task_api_redis_test ;;
    e2e-redis-test) task_e2e_redis_test ;;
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
