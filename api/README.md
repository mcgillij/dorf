# DORF API

FastAPI shim between the Godot desktop pet and the Discord bot's Redis queues.

## What it does

- `POST /api/process_query` submits `{"query": ...}` and returns `{"unique_id": ...}`.
  The worker receives the text on `response_queue` with `source: "godot"`.
  Send an `Idempotency-Key` header with 1–128 ASCII letters, digits, hyphens, or underscores
  to retry the same submission. The server returns the same ID for one hour.
  Reusing the key with different text returns HTTP 409.
- `POST /api/fetch_response` takes `{"unique_id": ...}` and returns `{"response": ...}`
  or HTTP 504 after 125 seconds. Pet answers can be fetched again for one hour.
- `GET /api/tts/{unique_id}` serves the pet's WAV when synthesis has finished.
  On HTTP 404, `X-Dorf-TTS-State` reports `pending`, `failed`, or `unavailable`.
- `GET /api/avatar_state` reads the avatar state from Redis and defaults to `"idle"`.
- `GET /api/health` reports whether the API is running and whether its Redis ping
  succeeds. `just check` requires `redis: true` in the response.
- `GET /api/pet/status` checks the configured API token and Redis readiness for
  Android’s **Test & save**. It returns HTTP 503 when the token is unset or Redis is unavailable.

## Configuration

Copy [`.env.example`](.env.example) to `api/.env`. Match the client Redis settings.
The API reads this file relative to `main.py`.

| Var | Required | Notes |
|---|---|---|
| `REDIS_HOST` | no (default `localhost`) | |
| `REDIS_PORT` | no (default `6379`) | |
| `REDIS_PASSWORD` | **yes** against the deployed Redis (`client/docker-compose.yml` sets `--requirepass`) | |
| `REDIS_DB` | no (default `0`) | Must match the client. |
| `DORF_API_TOKEN` | recommended | Set the same value for Godot, which sends it as `X-Dorf-Token`. Leaving it empty disables token checks. |

## Run

```sh
cd api
poetry install
poetry run uvicorn main:app --host 127.0.0.1 --port 8100
```

From `client/`, `just api` runs the same command. `just install-services`
copies the systemd user units for managed deployments. See the
[checkout setup](../README.md#set-up-a-checkout) for the full stack.
