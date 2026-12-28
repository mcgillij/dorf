#!/usr/bin/env bash
# Run the end-to-end queue integration test with a disposable Redis 8 server.
# Needs the API and client virtualenvs installed; override interpreter paths
# with DORF_E2E_API_PYTHON and DORF_E2E_CLIENT_PYTHON when they live elsewhere.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"
api_python="${DORF_E2E_API_PYTHON:-$repo_root/api/.venv/bin/python}"
client_python="${DORF_E2E_CLIENT_PYTHON:-$repo_root/client/.venv/bin/python}"

if [[ ! -x "$api_python" ]]; then
    echo "e2e-redis-test: API python not found/executable: $api_python" >&2
    echo "e2e-redis-test: run 'cd api && poetry install' or set DORF_E2E_API_PYTHON" >&2
    exit 1
fi
if [[ ! -x "$client_python" ]]; then
    echo "e2e-redis-test: client python not found/executable: $client_python" >&2
    echo "e2e-redis-test: run 'cd client && poetry install' or set DORF_E2E_CLIENT_PYTHON" >&2
    exit 1
fi

container=$(docker run --rm -d -p 127.0.0.1::6379 redis:8-alpine redis-server --save "" --appendonly no)
trap 'docker stop --time 3 "$container" >/dev/null' EXIT
binding=$(docker port "$container" 6379/tcp)
if [[ $binding != 127.0.0.1:* ]]; then
    echo "e2e-redis-test: unexpected Redis binding: $binding" >&2
    exit 1
fi

for _ in {1..40}; do
    if docker exec "$container" redis-cli ping | grep -q PONG; then
        port="${binding##*:}"
        echo "e2e-redis-test: running API ASGI + client stub workers against 127.0.0.1:$port"
        (
            cd "$repo_root/api"
            DORF_TEST_REDIS_PORT="$port" \
            DORF_CLIENT_PYTHON="$client_python" \
            "$api_python" -m pytest -q tests/test_queue_e2e.py
        )
        exit
    fi
    sleep 0.25
done
echo "e2e-redis-test: disposable Redis did not start" >&2
exit 1
