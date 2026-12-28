# DORF API

FastAPI shim between the Godot desktop pet and the Discord bot's Redis queues.

## What it does

- `POST /api/process_query` submits `{"query": ...}` and returns `{"unique_id": ...}`.
  Desktop submissions use the Godot worker path. Android sends `"client":"android"`.
  Submissions are routed to explicit source queues: authenticated/mobile quick checks
  (`Service health`, `GPU load`) go to `pet_check_queue` and bypass model generation;
  Android generation goes to `response_android_queue`; desktop generation (including
  legacy unauthenticated local mode) goes to `response_desktop_queue`; follow-up
  `context` requests always use the generation queue. `response_queue` remains the
  Discord text queue and drains older pet jobs from pre-R5 APIs. Each source queue has
  its own bound in `shared/contract.json` (`queue_limits`), its own
  `worker_ready:<queue>` heartbeat, and its own single consumer task, so Android/desktop
  work is independent of Discord text and quick checks never wait behind generation.
  Both
  Android and desktop requests may attach a `context` object with a previous `question`
  (up to 1,000 characters) and `answer` (up to 4,000); malformed, blank, or oversized
  context returns HTTP 422. Desktop follow-up context is injected into the prompt when no
  stored memory history is active; memory continues to take precedence when enabled.
  Clients may send an optional `language` code from the shared catalog (`auto`, `en`,
  `en-US`, `en-GB`, `mr`, `hi`, `es`, `fr`, `de`, `pt`, `it`, `ja`, `zh`, `ko`, `ar`, `ru`).
  Unsupported values return HTTP 422. `language` is carried in the queued task and resolved
  in the worker as request > user preference > guild default > auto. Explicit `auto` detects
  the input language with a deterministic lightweight heuristic and replies in that language.
  Desktop requests may send `"speech": false` to defer TTS synthesis; the client can later call
  `POST /api/pet/requests/{id}/speech` to synthesize and fetch the desktop reply on demand.
  Clients may also send an optional `session_id` of 1–128 ASCII letters, digits, hyphens, or underscores
  to scope conversation memory. It is passed to the worker in the queued task. Pet memory
  takes effect only after `!memory pet on` (or `#memory pet on`) has enabled it.
  Clients may add an optional `attachments` array of up to 4 attachment IDs
  returned by `POST /api/attachments` (letters, digits, hyphens, underscores;
  unique ID per request, owned by the caller label, unexpired, and still present
  on disk). Attachments are validated before admission and included in the queued
  task as bounded descriptors (`attachment_id`, `media_id`, `kind`, `mime`,
  `bytes`, `width`, `height`, `name`, `expires_at`) without bytes or server
  paths. Quick checks are skipped when attachments are present.
  Send an `Idempotency-Key` header with 1–128 ASCII letters, digits, hyphens, or underscores
  to retry the same submission. The server returns the same ID for one hour.
  Changing the client mode, question, context, session ID, language, speech, or
  attachment list on retry returns HTTP 409.
  Prompts are limited to 4,000 characters and request bodies to 128 KiB. An
  unavailable worker, a full global queue, or a full per-client queue returns
  HTTP 503 with machine-readable codes `worker_offline` or `queue_full`. A
  caller over the per-client rate limit receives HTTP 429 with code
  `rate_limited`. All admission failures keep the uniform `{detail, code,
  request_id}` body and include `Retry-After`, `X-Queue-Depth`, and
  `X-Queue-Limit` headers (429 also includes `X-RateLimit-*`). Retries of
  accepted submissions still return their original ID. Redis admission errors
  return HTTP 503 with code `queue_unavailable`.
- `POST /api/fetch_response` takes `{"unique_id": ...}` and returns `{"response": ...}`
  or HTTP 504 after 125 seconds. Pet answers can be fetched again for one hour.
  This remains the long-poll fallback for clients that do not use SSE.
- Mobile results include `speech_on_demand: true`. **Service health** and **GPU load** also return a `card` with a Unix timestamp (`checked_at`) and labeled readings. Service health checks the worker’s `SERVICE_URLS`, or Dorf API/Redis and Whisper when the list is empty. Matching quick-check prompts (`Service health`, `GPU load`) from authenticated desktop requests are also routed to `pet_check_queue`; legacy unauthenticated desktop mode stays on the normal model path and never gains host diagnostics. Built-in checks skip automatic speech synthesis.
  Mobile pet/API results may also include a `media` array of generated images:
  `[{"id": "...", "url": "/api/media/<id>", "kind": "image", "mime": "image/png", "bytes": N, "width": W, "height": H}]`.
  Existing `links` and human-readable `response` fields are preserved; desktop
  responses remain plain text for backwards compatibility.
- `POST /api/attachments` (authenticated) accepts raw image bytes with
  `Content-Type` `image/png`, `image/jpeg`, `image/webp`, or `image/gif` and an
  optional `X-File-Name` display name. Bodies are bounded by the shared contract
  `media_max_bytes` (default 5 MiB / `MEDIA_MAX_BYTES`); magic bytes, format,
  and dimensions (`media_max_dimension`, default 8192) are validated with
  stdlib parsers. Files are written atomically (`0600`) under `API_MEDIA_DIR`
  (default `<repo>/client/output/api-media`) with symlink/path-escape
  protection; metadata lives at `api_attachment:<id>` with
  `MEDIA_ATTACHMENT_TTL_S` and a per-caller attachment cap
  (`MEDIA_ATTACHMENT_MAX_PER_CALLER`, default 20). Success returns HTTP 201:
  `{"attachment_id":"<id>","media_id":"<id>","kind":"image","mime":"image/png","bytes":N,"width":W,"height":H,"expires_at":<unix>,"url":"/api/media/<id>"}`.
  Errors use the uniform `{detail, code, request_id}` body: `415 unsupported_media_type`,
  `413 media_too_large`, `422 invalid_media`, `429 attachment_limit`,
  `503 media_unavailable`.
- `DELETE /api/attachments/{attachment_id}` (authenticated) discards an unused
  attachment owned by the caller, deleting its Redis key and stored file; unknown,
  expired, or other-caller IDs return 404 (`not_found`).
- `GET /api/media/{media_id}` (authenticated) serves stored uploaded or generated
  images with the validated `Content-Type`, an `inline` Content-Disposition using
  only the opaque ID, `Cache-Control: private, max-age=300`, and
  `X-Content-Type-Options: nosniff`. Unknown/expired IDs, missing files,
  symlinks, and unsafe paths return 404; no server paths are disclosed.
  Generated media keys use `api_media:<id>` with `MEDIA_OUTPUT_TTL_S` metadata;
  request purge/delete removes associated media keys and files, and expired
  files are swept opportunistically.
  Provider vision/pixel inspection is not implemented (`media.vision: false`):
  the worker adds bounded attachment metadata markers to the model prompt and
  tool context, never image bytes or absolute paths.
- `GET /api/pet/requests/{unique_id}` reports the mobile request’s stage. While running, it can be `queued`, `working`, `checking_services`, `checking_gpu`, or `generating`; the published reply determines `ready`, `failed`, or `cancelled`. Expired or unknown IDs return HTTP 404. Existing mobile stage values stay compatible.
- `GET /api/requests` is the authenticated (legacy local mode allowed) recent
  request history. `?limit=` defaults to 20 and is bounded to 1..50 (HTTP 422
  outside the range). Entries are newest first, metadata only, and never include
  prompts, follow-up context, or answers. Each entry returns `request_id`,
  `stage`, `source`/`client`, `caller`, `queue`, cancellation/result/TTS status,
  and timestamps, merged with the live `request_stage`/result/TTS keys. History
  is bounded by `REQUEST_HISTORY_MAX` and expires with `REQUEST_HISTORY_TTL_S`.
- `GET /api/requests/{unique_id}` is the authenticated unified request view for desktop and mobile. It returns the stage plus `queued_at`, `started_at`, `updated_at`, `finished_at`, `elapsed_seconds`, `source`/`client`, `caller`, `queue`, bounded `queue_position` and `queue_depth`, result readiness (`result_status`, `result_ready`, `result_available`), cancellation state, and TTS state (`tts_queued`, `tts_generating`, `tts_ready`, `tts_failed`, `tts_cancelled`). The worker writes rich timing to `request_stage:{id}`; mobile `pet_stage:{id}` keeps its plain string values.
- `GET /api/requests/{unique_id}/events` (alias `GET /api/v1/requests/{unique_id}/events`) is the authenticated Server-Sent Events stream (`text/event-stream`). Events are `stage`, `text_delta`, `text_final`, `tts_ready`, and `error`; heartbeat comment lines keep idle streams alive. The stream ends at terminal `ready`/`failed`/`cancelled` (waiting for pending desktop TTS to finish) and is bounded by `STREAM_MAX_WAIT_S`. Reconnect with the standard `Last-Event-ID` header or `?since=<cursor>` query parameter; stored event IDs are monotonic per request. The event log (`request_event:{id}`, bounded by `REQUEST_EVENT_MAX` and `REQUEST_EVENT_TTL_S`) is written by the bot worker; the stream also snapshots current unified state for legacy/partially written requests. Prompt/answer text is never added to request history or logs, and cancellation/purge clean up the stream state. Existing `POST /api/fetch_response` long-polling remains available for older clients.
- `POST /api/pet/requests/{unique_id}/cancel` (alias `POST /api/requests/{unique_id}/cancel`) atomically removes a pending or in-flight job from the queue/inflight lists, stores `request_cancel:{id}` with a TTL, marks the stage `cancelled`, updates the request history entry, and writes a cancellation result (`pet_result` with `cancelled: true` or an empty `pet_response`) without overwriting a ready answer. It returns HTTP 202; repeating it returns HTTP 202 with `already_cancelled`. Ready/finished requests return HTTP 409, and unknown/expired IDs return HTTP 404. The bot worker checks the marker before the model call, before publishing, and before TTS synthesis, then cleans the marker.
- `DELETE /api/requests/{unique_id}` keeps the R1 cancellation semantics for
  pending and already-cancelled requests (HTTP 202), and purges completed
  ready/failed requests (HTTP 200, `status: "purged"`).
- `DELETE /api/requests/{unique_id}/purge` (alias `POST
  /api/requests/{unique_id}/purge`) removes all stored state for one request:
  `request_stage`, `pet_stage`, `pet_result`, `pet_response`, `response`,
  `pet_tts`, `pet_tts_requested`, `pet_tts_error`, `request_cancel`,
  `request_history`, `request_caller`, matching `pet_submission` is untouched,
  queued/in-flight queue entries are removed, the history index entry is
  removed, and the request's `pet_<id>.wav` is deleted from
  `AUDIO_OUTPUT_DIR/pet-speech` with symlink/path-escape protection. Returns
  HTTP 200 with counts, HTTP 404 for unknown IDs (a repeated purge is 404), 422
  for invalid IDs, 503 on Redis failure.
- `POST /api/pet/requests/{unique_id}/speech` schedules audio for a saved mobile or desktop reply and returns HTTP 202. Repeated requests share the pending job or cached audio. Desktop clients can submit with `"speech": false` to defer synthesis until this call. Unknown or expired replies return HTTP 404.
  A missing file can be regenerated. After synthesis fails, wait 15 seconds
  before retrying. Earlier retries receive HTTP 429 and a `Retry-After` header.
  A Redis outage returns HTTP 503 on status, result and speech reads.
- `GET /api/tts/{unique_id}` serves the pet's WAV when synthesis has finished.
  On HTTP 404, `X-Dorf-TTS-State` reports `pending`, `failed`, or `unavailable`.
- `GET /api/tts/voices` (authenticated; legacy local mode allowed) returns the
  shared TTS provider catalog: capabilities, languages, speeds, and voices.
- `GET /api/avatar_state` returns `"idle"` if the Redis key is missing, or HTTP 503 if the read fails.
- `GET /api/health` (alias `GET /api/status`) keeps `status` and `redis` for
  simple probes and adds `version`, `git_sha`, `uptime_seconds`, `timestamp`, and
  a `components` map. Components report Redis ping latency, required source/check
  worker heartbeat ages (`worker_ready:*` for `response_queue`,
  `response_android_queue`, `response_desktop_queue`, `pet_check_queue`), queue
  depths and per-queue limits, dead-letter counts,
  TTS readiness (`tts_ready:*`/`tts_error:*` when reported), optional Whisper
  HTTP (`WHISPER_URL`) and model endpoint (`LMSTUDIO_URL`/`LLM_HOST`) probes,
  and optional Discord heartbeats (`discord_heartbeat:*`). Optional components
  are marked `unconfigured`/`unknown` instead of failing basic readiness.
  `status` becomes `degraded` when Redis, a required worker, a full queue, dead
  letters, or a configured optional dependency is unhealthy; probes still see
  HTTP 200 and `redis: true`. `just check` uses these deep checks and skips
  unconfigured optional components.
- `GET /api/pet/status` checks access, Redis, and all required reply worker heartbeats (`response_queue`, `response_android_queue`, `response_desktop_queue`, `pet_check_queue`) for Android’s **Test** button. It returns HTTP 503 when authentication is unconfigured or a required reply worker is unavailable.
- `GET /api/version` (alias `GET /api/v1/version`) returns the API version, git SHA, contract schema version, and advertised features including effective limits, admission codes, rate limits, and request history settings. `GET /api/capabilities` (alias `GET /api/v1/capabilities`) returns feature flags (`request_cancel`, `unified_stages`, `streaming: true`, `tts_on_demand`, `request_history`, `request_purge`, `admission_feedback`, `scoped_clients`, `per_client_rate_limit`, `per_client_queue_limit`, `language_preferences`, `translation`, `desktop_followup_context`, `desktop_quick_checks`, `source_queues`,
  `attachments`, `media`, `media_input`, `media_output`) plus a `media` object
  (`vision`, limits, MIME types, endpoints, status codes), plus
  `queue_sources` (`discord`/`android`/`desktop`/`quick` → queue names),
  `context_clients`, `quick_check_clients`, the `languages` catalog/default, and
  limits (prompt/body/follow-up limits, per-queue `queue_limits`, effective TTLs,
  rate-limit/quota values, history bounds, admin dead-letter bounds, streaming
  heartbeat/wait/event bounds), `admission`, `rate_limits`, `history`, `purge`,
  `stream` (transport, endpoint, events, reconnect modes, content type), and
  `clients` metadata so clients can feature-gate new behavior without changing `/api/pet/status`. Existing `/api`, `/api/health`, and `/api/status` paths keep working.
- `GET /metrics` is an optional Prometheus text-exposition endpoint. It is disabled by default and returns HTTP 404 unless `METRICS_ENABLED=true`. When `METRICS_TOKEN` is configured, scrapers must send `Authorization: Bearer <token>` or `X-Metrics-Token`; the comparison is constant-time and ordinary pet/desktop tokens are not accepted as metrics tokens. Metrics cover queue depths/limits, worker readiness/heartbeat ages, dead-letter counts, bounded request-history outcome/latency aggregates, TTS provider errors/failure markers, voice/avatar and Discord heartbeat activity markers, Redis availability/latency, and API uptime/version. Prompts, answers, context, dead-letter payloads, and tokens are never exposed; Redis outages return HTTP 200 with `dorf_metrics_redis_up 0` plus static metrics. See [docs/monitoring.md](../docs/monitoring.md) for scrape and alert examples.
- `GET /api/admin/queues` (admin token required) returns depths, limits, and in-flight counts for every contract queue.
- `GET /api/admin/deadletters?queue=...&limit=...` (admin token required) returns bounded, redacted dead-letter counts and metadata samples. `limit` is 1..100 (default 20); unknown queues return HTTP 422 (`invalid_queue`). Payloads, prompts, answers, and raw items are stripped and replaced with safe metadata plus size/redaction counts.
- `POST /api/admin/deadletters/{queue}/requeue?limit=...` (admin token required) moves up to `limit` (1..100, default 20) valid dead letters to their mapped work queues. Invalid/unmappable records are skipped and reported only by reason. `POST /api/admin/deadletters/{queue}/purge?limit=...` removes up to `limit` items from the head of the queue. Both are bounded and return counts/destination summaries without payload content.
- `GET /api/admin/config` (admin token required) returns a non-secret summary of API version/uptime, capabilities/limits, language catalog, TTS provider summary, persona defaults, auth/token configuration booleans, Redis host/db/password-configured flag, and request history/rate-limit/TTL settings. Token values, passwords, prompt text, and payloads are never returned.
- All `/api/admin/*` routes require the dedicated `DORF_ADMIN_TOKEN`; ordinary `DORF_API_TOKEN`/`DORF_CLIENT_TOKENS` credentials are rejected (HTTP 403). When `DORF_ADMIN_TOKEN` is unset the admin API is disabled (HTTP 503, code `admin_disabled`). Missing/wrong tokens return HTTP 401 (code `unauthorized`); Redis failures return HTTP 503 (`queue_unavailable`). Every admin call emits a structured `admin.audit actor=... action=... target=... outcome=...` log line (with `code` on errors) and never logs payload content or tokens.

## API contract

Interactive docs live at `/docs` and the OpenAPI schema at `/openapi.json` (title `DORF API`, version from `shared/contract.json`, aligned with the root `VERSION` file). Every response includes `X-Request-ID`; a valid incoming value is echoed and otherwise the API generates one. Error responses keep the `detail` field and add a stable `code` plus `request_id`. See the [environment reference](../docs/environment.md), [architecture](../docs/architecture.md), [runbook](../docs/runbook.md), and [upgrade runbook](../docs/upgrade.md).

## Configuration

Upgrade the bot worker before the API. The source topology is declared in
`shared/contract.json` (`queue_sources` and `queue_limits`): Discord text uses
`response_queue`, Android generation uses `response_android_queue`, desktop
generation uses `response_desktop_queue`, and quick checks use
`pet_check_queue` to bypass long model calls. Follow-up `context` requests stay
on the generation queue even when the prompt matches a built-in check; legacy
unauthenticated desktop quick-check text stays on the normal generation path
and never gains diagnostics. Each queue has its own bound and readiness key
(`worker_ready:<queue>`), and the worker publishes readiness for every required
source/check queue after the Discord bot connects. `response_queue` also drains
pet jobs left there by older API versions. Admission failures report the
target queue's depth/limit and an adaptive `Retry-After`. The 120-second
generation budget includes time in the queue; the HTTP wait can expire
independently, and a retry can fetch the same ID. The independent source
consumers do not raise model capacity: `LLM_MAX_CONCURRENCY` on the client
still bounds concurrent LM Studio work.

Copy [`.env.example`](.env.example) to `api/.env`. Match the client Redis settings.
The API reads this file relative to `main.py`.

| Var | Required | Notes |
|---|---|---|
| `REDIS_HOST` | no (default `localhost`) | |
| `REDIS_PORT` | no (default `6379`) | |
| `REDIS_PASSWORD` | **yes** against the deployed Redis (`client/docker-compose.yml` sets `--requirepass`) | |
| `REDIS_DB` | no (default `0`) | Must match the client. |
| `DORF_API_TOKEN` | recommended | Set the same value for Godot, which sends it as `X-Dorf-Token`. Caller label defaults to `desktop`. Clients with this token can still use the API directly. |
| `DORF_CLIENT_TOKENS` | no | Named client tokens for scoped clients and per-label quotas. Accepts a JSON object `{"phone":"token"}`, a JSON list of `"label:token"` / `{"label","token"}` entries, or a comma list `phone:token,tablet:token`. Labels use `[A-Za-z0-9._-]{1,64}`; token values are compared in constant time and never logged or returned. Labels appear in stage/history metadata as `caller`. Default labels are `desktop` (legacy token), `tailscale`, and `legacy` (unauthenticated local mode). |
| `DORF_TAILSCALE_LOGIN` | for Android | Exact login of the allowed Tailscale user. Serve supplies the identity header. Caller label is `tailscale`. |
| `DORF_API_VERSION` | no | Overrides the API version reported by `/api/health`, `/api/version`, and `/api/capabilities`. |
| `GIT_SHA` / `DORF_GIT_SHA` | no | Overrides the git SHA reported by `/api/health` and `/api/version`; otherwise read best-effort from `.git`. |
| `WHISPER_URL` | no | Enables the optional Whisper HTTP health component (short timeout). |
| `LMSTUDIO_URL` / `LM_STUDIO_URL` / `LMSTUDIO_HOST` / `LLM_HOST` | no | Enables the optional model endpoint health component (short timeout). |
| `TTS_PROVIDER` | no | Adds this provider name to the optional TTS readiness lookup (default `kokoro` from the shared contract). |
| `RESPONSE_MAX_WAIT_S` | no | Long-poll wait for `/api/fetch_response` in seconds (default `125`). |
| `AUDIO_OUTPUT_DIR` | no | Shared with the client; API purges pet speech WAVs from `pet-speech/` here (default `output`). |
| `LOG_FORMAT` / `LOG_LEVEL` | no | `text`/`json` logging and Python log level (defaults `text`/`INFO`). |
| `RESPONSE_TTL_S` | no | Effective result/response TTL. Env override > shared contract `response_ttl_s` (default 3600); also read by the bot worker. |
| `REQUEST_STAGE_TTL_S` | no | Effective request stage TTL (env > contract `request_stage_ttl_s`, default 3600). |
| `REQUEST_CANCEL_TTL_S` | no | Cancel marker TTL (env > contract `request_cancel_ttl_s`, default 600). |
| `PET_TTS_TTL_S` | no | Pet TTS result/marker TTL (env > contract `pet_tts_ttl_s`, default 600). |
| `REQUEST_HISTORY_TTL_S` | no | Request history entry/index TTL (env > contract `request_history_ttl_s`, default 3600). |
| `REQUEST_HISTORY_MAX` | no | Maximum retained history entries (env > contract `request_history_max`, default 100); overflow entries are trimmed oldest-first. |
| `CLIENT_RATE_LIMIT_PER_MINUTE` | no | Per-caller fixed-window request limit (env > contract `client_rate_limit_per_minute`, default 60); `0` disables limiting. |
| `CLIENT_RATE_WINDOW_S` | no | Fixed rate-limit window in seconds (env > contract `client_rate_window_s`, default 60). |
| `CLIENT_QUEUE_LIMIT` | no | Per-caller queue cap inside the global queue limit (env > contract `client_queue_limit`, default 4); `0` disables the per-client cap. |
| `ADMISSION_RETRY_AFTER_MIN_S` / `ADMISSION_RETRY_AFTER_MAX_S` | no | Bounds for adaptive `Retry-After` on queue admission failures (contract defaults 1 / 30). |
| `METRICS_ENABLED` | no | Set to `true`/`1`/`yes`/`on` to expose `GET /metrics`. Disabled by default (opt-in). |
| `METRICS_TOKEN` | no | Optional Bearer/`X-Metrics-Token` token for `/metrics`; compared in constant time and separate from pet tokens. |
| `DORF_ADMIN_TOKEN` | no | Dedicated token for `/api/admin/*`. Unset disables the admin API with HTTP 503. Never share with ordinary pet/desktop tokens by default. |
| `REQUEST_EVENT_MAX` | no | Maximum retained SSE events per request (`request_event_max`, default 256). |
| `REQUEST_EVENT_TTL_S` | no | SSE event log/sequence TTL (`request_event_ttl_s`, default 3600). |
| `STREAM_HEARTBEAT_S` | no | Idle comment heartbeat interval for SSE streams (`stream_heartbeat_s`, default 15). |
| `STREAM_MAX_WAIT_S` | no | Maximum lifetime of one SSE stream before a `stream_timeout` error (`stream_max_wait_s`, default 125). |
| `STREAM_POLL_S` | no | Redis event/state poll interval for SSE streams (default 0.25). |
| `API_MEDIA_DIR` | no | Shared media storage directory (default `client/output/api-media`; relative values resolve under `client/`). |
| `MEDIA_MAX_BYTES` / `MEDIA_MAX_DIMENSION` | no | Image upload/output byte and dimension bounds (contract defaults 5242880 / 8192). |
| `MEDIA_MAX_REQUEST_ATTACHMENTS` | no | Maximum attachment IDs per query (contract default 4). |
| `MEDIA_ATTACHMENT_TTL_S` | no | Attachment metadata/file TTL (contract default 3600). |
| `MEDIA_ATTACHMENT_MAX_PER_CALLER` | no | Maximum live attachments per caller label (contract default 20). |
| `MEDIA_OUTPUT_TTL_S` | no | Generated media metadata TTL (contract default 3600). |

Retention and quota values are resolved at startup with `env > shared
contract`. Both `api/main.py` and `client/bot/constants.py` read the same
variables and contract defaults so the API and response worker stay in sync.
Per-source queue bounds are contract values (`queue_limits`), not new
environment variables; update the contract and tests together if tuning them.

Bind the API to loopback when using Serve identity. Other processes on the server are trusted. A user-owned phone signed in to the allowed account can use the private HTTPS route. With this setting enabled, protected routes require that login or a valid desktop token. Leaving both settings empty retains the legacy unauthenticated local mode.

For model tools, a valid token or the configured Serve identity grants access to host diagnostics and container logs. Legacy unauthenticated desktop requests can use time and weather only. The API derives this permission from authentication and ignores any permission flag in the request body. Upgrade the [bot worker](../client/README.md#diagnostic-tools) before or alongside the API so it enforces the permission on queued jobs.

## Language pipeline

The bot stores per-user language in `preferences.db` and per-guild defaults in `server_config.db`.
Discord users can run `!language` / `#language` (show), `language set <code>` (user preference),
and `language guild <code>` (Manage Server; guild default). `auto` detects the input language.
The worker resolves request > user preference > guild default > auto, answers in English or the
target language, translates the reply with the local translation wrappers when needed, and passes
the effective language to TTS when the provider supports it. Unsupported TTS languages fall back
to the default voice and record the reason in request stage metadata (`language.tts`). Existing
`translate_indian`/`translate_english` commands keep working as aliases of `to_english`/`to_marathi`.

## Run

```sh
cd api
poetry install
poetry run uvicorn main:app --host 127.0.0.1 --port 8100
```

From `client/`, `just api` runs the same command and `just logs api` follows
the API log (launcher files or `journalctl --user` depending on the detected
workflow). `just install-services` renders the hardened systemd user units with
the local checkout and Poetry paths. See the
[checkout setup](../README.md#set-up-a-checkout) for the full stack.

## Mock sandbox

For UI development without Redis, Discord, Docker, or LM Studio:

```sh
just mock-api
# or: cd api && poetry run uvicorn mock_app:app --host 127.0.0.1 --port 8100 --reload
```

`mock_app.py` mirrors the pet endpoints (health/status, capabilities/version,
media upload/serve/delete, attachment validation in process_query,
avatar state, process_query/fetch_response, request state/history/cancel/purge,
mobile status/speech, TTS voices and WAV download, and SSE events) from pure
in-memory state. It returns deterministic echo/stub replies, simulates stages
and queue positions, produces quick-check cards and links, generates a valid
WAV for speech requests, requires no credentials by default, and performs no
network or filesystem I/O. State resets on restart. `just api-watch` runs the
real `main:app` with reload on the same port.
