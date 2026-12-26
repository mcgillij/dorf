#!/usr/bin/env bash
# Run from api/ or client/ with the corresponding Python environment activated.
set -euo pipefail
test -f tests/test_redis_integration.py
container=$(docker run --rm -d -p 127.0.0.1::6379 redis:8-alpine redis-server --save "" --appendonly no)
trap 'docker stop --time 3 "$container" >/dev/null' EXIT
binding=$(docker port "$container" 6379/tcp)
[[ $binding == 127.0.0.1:* ]]
for _ in {1..40}; do
    if docker exec "$container" redis-cli ping | grep -q PONG; then
        DORF_TEST_REDIS_PORT="${binding##*:}" python -m pytest -q tests/test_redis_integration.py
        exit
    fi
    sleep 0.25
done
echo "Disposable Redis did not start" >&2
exit 1
