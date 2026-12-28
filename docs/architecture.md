# Architecture

DORF is a local-first stack: two Discord bots share one voice pipeline and a
Redis-backed request queue, a separate Whisper worker transcribes voice
capture, and a FastAPI service bridges the Godot desktop pet and Android app
to the same queues. The API and bots do not share a database; SQLite data is
owned and migrated by the client process, while Redis carries queue messages,
request state, and health heartbeats.

## Components

```
                         Discord Gateway / Voice
                         ▲                 │
      ┌──────────────────┴─────────────────▼──────────────────┐
      │ client/derfbot.py  (one Python process)               │
      │  DerfBot (prefix !)     NicBot (prefix #)             │
      │  cogs + response/check/pet-TTS/summarizer/voice worker │
      │  audio capture → whisper_queue, TTS → audio queues    │
      └───────┬─────────────────────────────┬──────────────────┘
              │ Redis (queues, keys, state) │ SQLite / Chroma (client-owned)
              ▼                             ▼
   ┌────────────────────┐          client/*.db, client/chromadb.db
   │ Redis :6379        │
   │ queues + keys      │◀──────────── api/main.py :8100 (FastAPI)
   └───────┬────────────┘          │ auth (X-Dorf-Token / Tailscale Serve)
           │                       │ process_query, fetch_response,
           │                       │ stages, history, cancel/purge, TTS,
           │                       │ health, version/capabilities, docs
           │                       ▼
   ┌───────┴────────────────┐    ┌──────────────────────────────┐
   │ client/whisper_worker  │    │ Godot 4.8 desktop pet        │
   │ (singleton STT process)│    │ Android app (Tailscale Serve)│
   │ whisper.cpp HTTP :9191 │    └──────────────────────────────┘
   └────────────────────────┘
              │
              ▼
   LM Studio local server (model/tools) · ComfyUI :8188 (optional images)
   Whisper container :9191 (ROCm) · Discord API/voice
```

- **`client/derfbot.py`** runs both Discord clients in one process. Each bot
  loads its cogs and supervises its own asyncio workers (Discord text
  response, Android/desktop pet generation, pet-check, pet-TTS, summarizer,
  voice-response, audio synthesis, playback, voice control) with restart
  backoff. Workers are started once per process after `on_ready` (specialized
  Discord workers are keyed per persona). Each response queue has exactly one
  consumer task in that process.
- **`client/whisper_worker.py`** is a separate process and holds the Redis
  singleton lock `whisper_worker_lock`; second instances exit rather than
  duplicate transcripts or speech.
- **`api/main.py`** is the only HTTP entry point for pet clients. It is bound
  to `127.0.0.1:8100` behind Tailscale Serve or exposed with a token; it uses
  the shared contract from `shared/contract.json` for queues, keys, payload
  limits, stage names, and capability flags. Interactive OpenAPI docs are at
  `/docs` and the schema at `/openapi.json`.
- **Redis** stores all queues, request/result/TTS/stage keys, rate-limit and
  history keys, and health heartbeats. It is a single shared database (`0` by
  default) configured identically in `client/.env` and `api/.env`.
- **External services** are optional/configured locally: LM Studio for model
  calls and tools, Whisper HTTP for STT, ComfyUI for images, Discord for
  bots/voice, Tailscale Serve for Android HTTPS/proxy identity, and ffmpeg
  for Opus conversion.

## Request and voice flows

### Desktop / mobile text query

1. Godot or Android sends `POST /api/process_query` with `query`, optional
   `client` (`android`), optional follow-up `context`, optional `session_id`,
   optional `attachments` (up to 4 image attachment IDs from `POST /api/attachments`),
   and an `Idempotency-Key` header for retries. The API validates attachment
   ownership/TTL/format and includes bounded descriptors in the queued task.
   The API authenticates the
   caller (desktop token or Tailscale login), enforces per-caller rate limits
   and the target queue's bound, records `pet_submission:<key>` for one hour,
   and pushes a queued task to its source queue:
   - `pet_check_queue` for authenticated/mobile built-in Service health / GPU
     load quick checks (no model call, bypasses generation);
   - `response_android_queue` for Android generation;
   - `response_desktop_queue` for desktop generation (authenticated or legacy
     unauthenticated local mode; legacy quick-check text still uses the model);
   - `response_queue` remains the Discord text queue and also drains older
     pet jobs submitted by pre-R5 API versions.
   Follow-up `context` requests always use the generation queue, never the
   quick queue.
2. Each queue has its own single bot consumer. The worker claims the task,
   writes `request_stage:<id>` (and `pet_stage:<id>` for mobile), runs a
   model/tool path within the shared deadline, and publishes a result based on
   the task source, not the queue name: `pet_result:<id>` for Android,
   `pet_response:<id>` for Godot (with a synthesized pet WAV), or
   `response:<id>` for Discord text. Legacy-queued pet tasks are identified by
   their `source` field and keep working on `response_queue`.
3. The API returns results via `/api/pet/requests/{id}` (mobile stage),
   `/api/fetch_response` or `/api/pet/requests/{id}` (result), and Godot
   polls `/api/pet/requests/{id}`/`/api/tts/{id}`. `/api/requests` exposes
   metadata-only history bounded by `REQUEST_HISTORY_MAX`/TTL. Mobile results
   may include a bounded `media` array for generated images served by
   `GET /api/media/{id}`.
4. Image attachments upload raw bytes to authenticated `POST /api/attachments`;
   validation uses stdlib magic/header parsing, writes files atomically under
   `API_MEDIA_DIR`, and stores metadata at `api_attachment:<id>` with TTL and
   per-caller bounds. `DELETE /api/attachments/{id}` discards unused uploads.
   The worker includes metadata-only attachment markers (vision is not
   implemented) and generated images from the public image tool register
   `api_media:<id>` keys; purge removes request media keys/files.

### Discord text

`!derf` / `#nic` enqueue a wrapper job on the persona response queue, wait up
to `RESPONSE_WAIT_MAX_S` for a response key, and delete it once consumed. The
worker writes `request_stage` for API-visible requests and publishes to the
persona response key. Tool permissions are decided from trusted caller
context; owner-only diagnostics require `OWNER_DISCORD_ID`.

### Discord voice

1. Voice capture writes a WAV job to `whisper_queue`; `whisper_worker.py`
   transcribes via `WHISPER_URL`, detects stop phrases/barge-in, applies wake
   aliases and capture-time follow-up routing, and pushes a response job to
   `voice_response_queue` or `voice_nic_response_queue` (or a stop command to
   `voice_control_*_queue`). Dead jobs go to `whisper_dead_queue` (bounded 200).
2. The bot's voice-response monitor runs the unified pipeline: model answer,
   optional transcript echo (`ECHO_PROMPT_TO_CHAT`), sentence/phrase chunking
   (`split_speech_chunks`), and ordered `TTSJob` enqueueing to `audio_queue` /
   `audio_nic_queue`. Progress is checkpointed in
   `voice_response_progress:<digest>` for retry recovery.
3. Audio workers synthesize chunks through `bot.tts` (Kokoro/Piper/fallback,
   WAV→Opus) and push `PlaybackJob`s to `playback_queue` / `playback_nic_queue`
   with a `voice_speech_published:<digest>` handoff marker. Playback enforces
   ascending chunk order (`PLAYBACK_ORDER_GAP_TIMEOUT_S`), bounded expiry,
   mute/opt-out, and stop cutoffs; voice control forwards `all` stops to the
   peer persona and records barge-in stops. TTS readiness/failure markers are
   `tts_ready:<provider>`, `tts_error:<provider>`, and `pet_tts_error:<id>`.
4. `/api/pet/requests/{id}/speech` schedules server-side synthesis for saved
   mobile replies on `pet_tts_queue`; the response worker writes
   `AUDIO_OUTPUT_DIR/pet-speech/pet_<id>.wav` and `pet_tts:<id>`, and the API
   serves it from `/api/tts/{id}`. See [voice-pipeline.md](voice-pipeline.md).

### Health and connectivity

`GET /api/health` (alias `/api/status`) reports Redis, version/git SHA,
uptime, required/optional worker heartbeats (`worker_ready:<queue>`), queue
depths against contract limits, dead-letter counts, TTS markers, optional
Whisper/LM Studio probes, optional Discord heartbeats, and component status;
`GET /api/pet/status` checks auth, Redis, and every required source/check
worker heartbeat. `just status`/`just check` combines these with local process
discovery (`client/scripts/manage_stack.py`, `client/scripts/check_stack.py`).
`manage_stack.py` is the single lifecycle implementation for
start/stop/restart/status/logs with component selectors and `--apps-only`;
root and client Justfiles and the deprecated `startup`/`kill`/`restart` shims
delegate to it. `client/scripts/logs.py` detects launcher vs systemd user
units (journal/Compose in systemd mode) and `scripts/preflight.py` reports the
same workflow/log guidance. Optional hardened systemd user units live in
`client/deploy/systemd/` and are rendered for the local checkout by
`client/scripts/install_services.py`.

### Development sandbox

`api/mock_app.py` is a standalone FastAPI app for desktop/Android UI work
without Discord credentials, Redis/Docker, or LM Studio. It keeps requests,
history, cancellation, fake stage/queue progression, quick-check cards/links,
speech state, valid generated WAV bytes, and SSE events in memory with a
deterministic echo/stub model. It does not modify `api/main.py` or connect to
external services; run it with `just mock-api` (`uvicorn mock_app:app`).

## Redis contract

Queue names and key prefixes live in `shared/contract.json`, validated by
both `api/contract.py` and `client/bot/contract.py`.

### Queues

| Queue | Producer | Consumer(s) |
|---|---|---|
| `response_queue` | Discord text jobs (Derf); legacy pet jobs from older APIs during rollout | Derf response worker (single consumer) |
| `response_android_queue` | API Android generation submissions | Derf Android response worker (single consumer) |
| `response_desktop_queue` | API desktop/Godot generation submissions (including legacy unauthenticated desktop) | Derf desktop response worker (single consumer) |
| `pet_check_queue` | API quick checks (authenticated desktop and Android) | Derf pet-check worker (single consumer) |
| `pet_tts_queue` | API mobile/desktop speech requests and desktop auto-TTS | Derf pet-TTS worker (single consumer) |
| `response_nic_queue` | Nic Discord text jobs | Nic response worker |
| `voice_response_queue` / `voice_nic_response_queue` | Whisper worker voice transcript jobs | Persona voice-response monitors |
| `summarizer_queue` / `nic_summarizer_queue` | Unified pipeline for long answers | Persona summarizer workers |
| `audio_queue` / `audio_nic_queue` | Unified pipeline TTS chunks | Persona audio synthesis workers (single consumer each) |
| `playback_queue` / `playback_nic_queue` | Audio workers after Opus conversion | Persona playback workers |
| `voice_control_derf_queue` / `voice_control_nic_queue` | Whisper stop/barge-in handling | Persona voice control monitors |
| `whisper_queue` | Bot audio capture | Whisper worker (single consumer; singleton lock) |
| `whisper_inflight_queue` | Whisper worker claim | Whisper worker reaper/recovery |
| `whisper_dead_queue` | Whisper failure/reject paths | Admin `!deadletters` / diagnostics (bounded 200) |
| `voice_response_dead_queue` / `voice_speech_dead_queue` | Failed voice response/speech operations | Admin `!deadletters` / diagnostics (bounded 200) |

### Source/priority semantics

`shared/contract.json` maps roadmap source names in `queue_sources`
(`discord` → `response_queue`, `android` → `response_android_queue`,
`desktop` → `response_desktop_queue`, `quick` → `pet_check_queue`) and gives
each source queue its own `queue_limits` entry and `worker_ready:<queue>`
heartbeat key.

- Quick checks bypass generation entirely on their own consumer.
- Android and desktop generation have independent queues/consumers and do not
  wait behind Discord text work or each other.
- Fairness is bounded by per-queue admission limits (adaptive `Retry-After`
  and `X-Queue-Depth`/`X-Queue-Limit` headers report the target queue), the
  per-caller rate limit, and the per-caller queue cap within the target queue.
- Independent consumers may wait concurrently, but actual model work remains
  bounded by `LLM_MAX_CONCURRENCY` (`_chat_pool`) and the bounded tool pool;
  do not run a second bot process to add workers because every queue assumes a
  single consumer.
- The worker writes stage/result/TTS state keyed by task source; cancellation,
  purge, unified status, SSE, history, and admin requeue scan all response
  queues (`response_queue`, `response_android_queue`,
  `response_desktop_queue`, `pet_check_queue`) plus their `<queue>:inflight`
  lists and `pet_tts_queue`.

Speech queues use `<queue>:inflight` lists and `BLMOVE` claims so a crashed
worker's claimed item is recoverable; text response workers also use the
`SpeechQueue` claim/settle pattern.

### Redis key prefixes and state

| Key / prefix | Owner | Purpose |
|---|---|---|
| `response:<id>`, `response_nic:<id>` | Response worker | Discord text result (TTL `RESPONSE_TTL_S`) |
| `pet_response:<id>`, `pet_result:<id>` | Response worker / API | Desktop and mobile query results |
| `pet_stage:<id>`, `request_stage:<id>` | API/worker | Plain mobile stage and rich unified stage JSON |
| `pet_submission:<key>` | API | Idempotency record (one hour, includes client mode/digest) |
| `api_attachment:<id>` | API | Uploaded image metadata (TTL `MEDIA_ATTACHMENT_TTL_S`, owner label, bounded descriptors; no bytes/paths) |
| `api_media:<id>` | Client image tool/API | Generated image metadata (TTL `MEDIA_OUTPUT_TTL_S`; optional `request_id` for purge cleanup) |
| `pet_tts:<id>`, `pet_tts_requested:<id>`, `pet_tts_error:<id>` | Worker/API | Pet WAV path/result, pending marker, failure marker |
| `request_cancel:<id>` | API/worker | Cancellation marker |
| `request_history:<id>`, `request_history_index:recent`, `request_caller:<id>` | API | Metadata history and caller label |
| `client_rate:<caller>` | API | Fixed-window per-caller rate counter |
| `summarizer:<id>` | Summarizer worker | Long-answer summary |
| `mention_map:<id>` | Bot/worker | Discord mention placeholders restored in replies |
| `worker_ready:<queue>` | Response source/check workers (`response_queue`, `response_android_queue`, `response_desktop_queue`, `pet_check_queue`, etc.) | Heartbeat TTL 15s |
| `tts_ready:<provider>`, `tts_error:<provider>` | TTS workers | Readiness TTL 15s / failure TTL 300s |
| `discord_heartbeat:<bot>` | Bots | Gateway heartbeat TTL 15s |
| `avatar_state` | Bot/metadata | Last avatar state |
| `voice_stop_before:<guild>:<channel>:<target>` | Voice control | Stop cutoff timestamp |
| `voice_stop_forwarded:<guild>:<channel>:<peer>:<timestamp>` | Voice control | Stop forwarding dedupe marker |
| `voice_barge_in_stop:<trace>` | Whisper worker | Barge-in stop dedupe marker |
| `voice_dispatch_pending:<trace>` / `voice_dispatched:<trace>` | Whisper worker | Prepared route / dispatch dedupe |
| `voice_session:<guild>:<channel>:<user>[:captured_at_us]` | Whisper worker | Follow-up routing session |
| `voice_response_progress:<digest>` | Voice response worker | Pipeline checkpoint |
| `voice_speech_published:<digest>` | Audio worker | Published playback handoff marker |
| `whisper_worker_lock` | Whisper worker | Singleton lease |
| `reminder_events` | Reminders | Bounded recent delivery events (1000) |
| tool caches (`docker_status:cache*`, `weather:cache:*`, etc.) | Bot tools | Short-lived cached statuses |

## Storage ownership

The API has no SQLite database. It reads/writes Redis keys, the pet speech
WAV directory (`AUDIO_OUTPUT_DIR/pet-speech`), and image media files under
`API_MEDIA_DIR` (default `client/output/api-media`; shared with the client image
tool, atomic writes, no symlinks/path escapes). Attachment/output metadata
expires via Redis TTL; purge and delete remove keys/files, and expired files are
swept opportunistically. The client process owns and
migrates every SQLite database under `client/` (or the configured override
paths) using `client/bot/migrations.py`; existing populated databases are
backed up under `client/backups/pre-migration/` before pending migrations.
`voice_responses.db` is also opened by `whisper_worker.py` via the same
migration/runtime helpers. Chroma lives in `client/chromadb.db/`.

| Database | Main owner | Contents |
|---|---|---|
| `voice_responses.db` | Whisper worker + bots | Voice transcripts (one per trace ID), read by voice admin commands |
| `chat_history.db` | Bot | Opt-in text/voice/pet conversation turns (`CHAT_HISTORY_DB`) |
| `avatar_state.db` | Bot | Avatar state persistence/legacy state |
| `emojis.db` | Bot | Emoji usage and daily stats |
| `macros.db` | Bot | Custom macros, aliases, descriptions |
| `faction_data.db` | Bot | Factions, users, wars, emoji scores, war history |
| `metrics.db` | Bot | Activity events, weekly archives, reports |
| `news_agent.db` / `insult.db` | Bot | Scheduled news/QA task tables |
| `xp_users.db` | Bot | XP/levels, prestige, level roles, role mappings |
| `quotes.db` | Bot | Guild/channel-scoped quotes |
| `adventure.db` | Bot | Persistent adventures/quest history (`ADVENTURE_DB`) |
| `preferences.db` | Bot | Shared user preferences (`PREFERENCES_DB`) |
| `reminders.db` | Bot | Persistent reminders/timers (`REMINDERS_DB`) |
| `server_config.db` | Bot | Guild ignore rules, user opt-outs, retention (`SERVER_CONFIG_DB`) |
| `notes.db` | Bot | Notes and checklists (`NOTES_DB`) |
| `voice_ops.db` | Bot | Voice settings, per-user controls, metrics (`VOICE_OPS_DB`) |
| `moderation.db` | Bot | Moderation warnings (`MODERATION_DB`) |
| `chromadb.db/chroma.sqlite3` | Bot | RAG vector collection plus binary index files |
| Redis volume | Compose Redis | Queues, state, heartbeats (`just backup` snapshots via RDB when available) |

SQLite files use WAL mode and a 5-second busy timeout (`ensure_sqlite_pragmas`
at bot startup and `open_db`). `just backup` snapshots SQLite online and
ChromA/Redis as available; see [runbook.md](runbook.md) and
[upgrade.md](upgrade.md) for rollback/restore procedures.

## Configuration and versioning

All environment variables and defaults are documented in
[environment.md](environment.md); `.env.example` files mirror the main
options. The single version source is root `VERSION`, synchronized by
`scripts/version.py sync` into client/API pyprojects, `shared/contract.json`
(which the API reports as `app.version`), the client `about` fallback in
`client/bot/misc.py`, Godot `project.godot`, and Android
`versionName`/`versionCode`. `scripts/deps_check.py` guards Python range
alignment and dependency pins, and CI runs `poetry check --lock` for both
projects.
