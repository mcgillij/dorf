# DORF API

FastAPI shim between the Godot desktop pet and the Discord bot's Redis queues.

## What it does

- `POST /api/process_query` submits `{"query": ...}` and returns `{"unique_id": ...}`.
  Desktop submissions use the Godot worker path. Android sends `"client":"android"` and can attach a `context` object with a previous `question` (up to 1,000 characters) and `answer` (up to 4,000).
  Send an `Idempotency-Key` header with 1–128 ASCII letters, digits, hyphens, or underscores
  to retry the same submission. The server returns the same ID for one hour.
  Changing the question or its context on retry returns HTTP 409.
- `POST /api/fetch_response` takes `{"unique_id": ...}` and returns `{"response": ...}`
  or HTTP 504 after 125 seconds. Pet answers can be fetched again for one hour.
- Mobile results include `speech_on_demand: true`. **Service health** and **GPU load** also return a `card` with a Unix timestamp (`checked_at`) and labeled readings. Service health checks the worker’s `SERVICE_URLS`, or Dorf API/Redis and Whisper when the list is empty.
- `GET /api/pet/requests/{unique_id}` reports the mobile request’s stage. While running, it can be `queued`, `working`, `checking_services`, or `checking_gpu`. The published reply determines `ready` or `failed`. Expired or unknown IDs return HTTP 404.
- `POST /api/pet/requests/{unique_id}/speech` schedules audio for a saved mobile reply and returns HTTP 202. Repeated requests share the pending job or cached audio. Unknown or expired replies return HTTP 404.
- `GET /api/tts/{unique_id}` serves the pet's WAV when synthesis has finished.
  On HTTP 404, `X-Dorf-TTS-State` reports `pending`, `failed`, or `unavailable`.
- `GET /api/avatar_state` reads the avatar state from Redis and defaults to `"idle"`.
- `GET /api/health` reports whether the API is running and whether its Redis ping
  succeeds. `just check` requires `redis: true` in the response.
- `GET /api/pet/status` checks access and Redis readiness for Android’s **Test** button. It returns HTTP 503 if neither authentication method is configured or Redis is unavailable.

## Configuration

Copy [`.env.example`](.env.example) to `api/.env`. Match the client Redis settings.
The API reads this file relative to `main.py`.

| Var | Required | Notes |
|---|---|---|
| `REDIS_HOST` | no (default `localhost`) | |
| `REDIS_PORT` | no (default `6379`) | |
| `REDIS_PASSWORD` | **yes** against the deployed Redis (`client/docker-compose.yml` sets `--requirepass`) | |
| `REDIS_DB` | no (default `0`) | Must match the client. |
| `DORF_API_TOKEN` | recommended | Set the same value for Godot, which sends it as `X-Dorf-Token`. Clients with this token can still use the API directly. |
| `DORF_TAILSCALE_LOGIN` | for Android | Exact login of the allowed Tailscale user. Serve supplies the identity header. |

Bind the API to loopback when using Serve identity. Other processes on the server are trusted. A user-owned phone signed in to the allowed account can use the private HTTPS route. With this setting enabled, protected routes require that login or a valid desktop token. Leaving both settings empty retains the legacy unauthenticated local mode.

## Run

```sh
cd api
poetry install
poetry run uvicorn main:app --host 127.0.0.1 --port 8100
```

From `client/`, `just api` runs the same command. `just install-services`
copies the systemd user units for managed deployments. See the
[checkout setup](../README.md#set-up-a-checkout) for the full stack.
