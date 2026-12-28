# Environment reference

DORF reads configuration from three ignored dotenv files (`root/.env`,
`client/.env`, `api/.env`) and from exported process variables. Run
`just init-env` to create missing files with generated shared Redis/API
secrets, then `just validate-env` or `just doctor` to check required values,
permissions, Redis/API parity, and typed options. The complete key list is
tested against production code (`tests/test_env_reference.py`).

Legend: **Required** means the service or preflight expects a non-empty value
for a normal deployment; **Optional** values fall back to the listed default.
Empty optional values are treated as unset. Secrets (`DISCORD_BOT_TOKEN`,
`NIC_DISCORD_BOT_TOKEN`, `REDIS_PASSWORD`, `DORF_API_TOKEN`,
`DORF_CLIENT_TOKENS`, `DORF_TAILSCALE_LOGIN`, `DORF_ADMIN_TOKEN`,
`METRICS_TOKEN`) belong only in the ignored
`.env` files or process environment, never in tracked files. Root `.env` is
not automatically loaded by the bot or API; export `DORF_API_URL` and
`DORF_API_TOKEN` in the shell for Godot and Android preflight tools.

## Root / shared / Godot

| Variable | Required | Default | Notes |
|---|---|---|---|
| `DORF_API_URL` | no | `http://127.0.0.1:8100` | API base URL for the Godot pet and the bot `!health` HTTP probe. Export before starting Godot. |
| `DORF_API_TOKEN` | recommended | empty | Shared secret sent by Godot as `X-Dorf-Token`; also read by `api/main.py`, `scripts/preflight.py`, and `android-app/preflight.py`. `just init-env` keeps root and API values in sync. |
| `DORF_MEMORY_FILE` | no | `user://dorf_memory.cfg` | Godot-only override for the persisted pet memory session file. |
| `DORF_STATE_FILE` | no | `user://dorf_state.cfg` | Godot-only override for the persisted prompt draft/history file. |
| `DORF_SETTINGS_FILE` | no | `user://dorf_settings.cfg` | Godot per-server connection/settings preferences file override. |
| `DORF_HISTORY_FILE` | no | `user://dorf_history.cfg` | Godot per-server reply transcript/history file override. |
| `DORF_REQUEST_FILE` | no | `user://dorf_request.cfg` | Godot accepted/pending request recovery record override. |
| `DORF_WINDOW_FILE` | no | `user://dorf_window.cfg` | Godot window/pet position persistence override. |
| `DORF_SUMMON_FILE` | no | `user://dorf_summon` | Godot summon-file path used by the optional global-hotkey fallback (`packaging/linux/dorf-summon.sh` writes it; the pet toggles the prompt and removes it). |
| `DORF_UPDATE_URL` | no | `https://api.github.com/repos/mcgillij/dorf/releases/latest` | Godot About dialog update-check endpoint override (expects `tag_name` or `version` JSON; manual/offline-safe). |
| `PATH` | no | system | Used by the Godot pet to locate optional desktop helpers (`notify-send`, `timeout`, `osascript`, PowerShell, or `yad`). |
| `DORF_LEGACY_URL` / `DORF_RETRY_URL` / `DORF_SMALL_URL` | test-only | empty | Loopback API prefixes injected by `tests/test_desktop_pet.py` for legacy/retry/capability-regression scenarios. |
| `DORF_VERSION` | no | `VERSION` / contract | Optional bot/API version display override (bot also accepts `BOT_VERSION`/`VERSION`; API also accepts `DORF_API_VERSION`/`API_VERSION`/`APP_VERSION`). |
| `VERSION` / `BOT_VERSION` | no | `0.1.0` | Bot `about`/`version` command display override. The repository version source is the tracked `VERSION` file. |
| `DORF_API_VERSION` / `API_VERSION` / `APP_VERSION` | no | shared contract | Overrides reported by API `/api/health`, `/api/version`, `/api/capabilities`; `DORF_API_VERSION` is checked first. |
| `GIT_SHA` / `DORF_GIT_SHA` | no | auto-detected | Git SHA override reported by `/api/health` and `/api/version`. |
| `DORF_BACKGROUND_BOT` | internal | empty | Set to `1` by `client/scripts/manage_stack.py` for background bot logs; not normally set by hand. |
| `XDG_CONFIG_HOME` | no | `~/.config` | Standard base directory used by `client/scripts/logs.py` to detect installed systemd user unit files under `systemd/user/`. |

## Discord bot client (`client/.env`)

| Variable | Required | Default | Notes |
|---|---|---|---|
| `DISCORD_BOT_TOKEN` | yes | empty | Derf bot token. |
| `NIC_DISCORD_BOT_TOKEN` | yes | empty | Nic bot token. |
| `GUILD_ID` | yes for guild features | `0` | Discord server ID; empty/invalid/`0` disables guild-scoped XP, factions, emoji, reports, schedules. |
| `SLASH_SYNC_GUILD_ID` | no | empty | Optional guild ID for immediate guild-scoped sync of each bot's slash/hybrid command tree during development; empty/`0` performs one global sync in the background after ready. |
| `VOICE_CHANNEL_ID` | yes | `0` | Voice channel ID the bots join/listen to. Integer. |
| `CHAT_CHANNEL_ID` | yes | `0` | Text channel used for voice transcripts, relays, and schedule posts. Integer. |
| `CAPTURE_PERSONA` | no | `derf` | Persona attributed to captured voice audio (`derf` or `nic`). |
| `OWNER_DISCORD_ID` | optional | empty | Discord user ID for privileged diagnostics/admin commands; empty disables owner-only paths. |
| `REDIS_HOST` | no | `localhost` | Must match `api/.env` after loopback normalization. |
| `REDIS_PORT` | no | `6379` | Must match `api/.env`. |
| `REDIS_DB` | no | `0` | Must match `api/.env`. |
| `REDIS_PASSWORD` | yes | empty | Shared with `api/.env`; `init-env` generates one. |
| `WHISPER_URL` | no | `http://127.0.0.1:9191/inference` | Whisper HTTP inference endpoint (also used by `api` health and `!health`). |
| `LLM_TIMEOUT_S` | no | `120` | Per-call LM Studio timeout in seconds. |
| `LLM_MAX_CONCURRENCY` | no | `2` | Maximum concurrent LM Studio calls across all response/voice consumers. Source queues add independent consumers (Discord, Android, desktop, quick), but model concurrency stays capped by this pool. |
| `LMSTUDIO_MODEL` | no | `qwen/qwen3-4b-2507` | Model key loaded by the headless LM Studio step of `just up` / `just restart`. |
| `LMSTUDIO_CLI` | no | `lms` or `~/.lmstudio/bin/lms` | Path or command name of the LM Studio CLI used to start the server and load the model. |
| `LMSTUDIO_PORT` | no | `1234` | Local LM Studio server port checked and started by the launcher. |
| `LMSTUDIO_CONTEXT_LENGTH` | no | `8192` | Context length passed to `lms load` to keep the KV cache within GPU memory. |
| `LMSTUDIO_TTL_S` | no | `86400` | Model idle TTL passed to `lms load`; `0` omits `--ttl` and keeps it loaded. |
| `CHAT_HISTORY_MAX_MESSAGES` | no | `40` | History context window count. |
| `CHAT_HISTORY_MAX_AGE_DAYS` | no | `14` | History context age limit. |
| `CHAT_HISTORY_MAX_CHARS` | no | `8000` | History context character budget. |
| `CHAT_HISTORY_RETENTION_DAYS` | no | `90` | Hourly retention sweep cutoff. |
| `CHAT_HISTORY_SESSION_TTL_HOURS` | no | `24` | Idle session expiry; `0` disables. |
| `CHAT_HISTORY_DB` | no | `client/chat_history.db` | Keep under `client/` for backups. |
| `WHISPER_MAX_ATTEMPTS` | no | `5` | Whisper job retry attempts. |
| `WHISPER_RETRY_BACKOFF_S` | no | `1` | Whisper retry backoff seconds. |
| `WHISPER_LEASE_S` | no | `120` | In-flight job lease before reaper requeues it. |
| `USER_AUDIO_DIR` | no | `user_audio` | Recorded user audio directory (paths stay under `client/`). |
| `USER_AUDIO_RETENTION_HOURS` | no | `24` | Hourly WAV retention cutoff. |
| `AUDIO_OUTPUT_DIR` | no | `output` | Output root for Discord speech (`discord-speech/`) and pet speech (`pet-speech/`); shared with API purge. |
| `PLAYBACK_TIMEOUT_S` | no | `300` | Playback duration guard. |
| `PLAYBACK_ORDER_GAP_TIMEOUT_S` | no | `2` | Wait for a missing earlier TTS chunk before skipping it. |
| `ECHO_PROMPT_TO_CHAT` | no | `false` | Echo voice prompts into the configured chat channel. |
| `RESPONSE_WAIT_MAX_S` | no | `120` | Bot text response wait deadline (contract default). |
| `TZ` | no | system | Timezone override used by daily reminder scheduling. |
| `TTS_PROVIDER` | no | `kokoro` | Registry key (`kokoro` or `piper`, or a registered custom provider). |
| `TTS_FALLBACK_PROVIDER` | no | empty | Comma-separated fallback providers tried in order after the primary fails. |
| `TTS_VOICE` / `TTS_VOICE_NICOLE` | no | `am_adam` / `af_nicole` | Fallback persona voices; `bot/personas.toml` values take precedence. |
| `KOKORO_DEVICE` | no | `cpu` | `cpu` or `gpu`; CPU suppresses CUDA/HIP/ROCm device visibility unless `gpu`. |
| `KOKORO_GPU` | no | empty | Device index exported to `CUDA_VISIBLE_DEVICES`, `HIP_VISIBLE_DEVICES`, `ROCR_VISIBLE_DEVICES` when `KOKORO_DEVICE=gpu`. |
| `PIPER_BIN` | no | `piper` | Piper executable path/name. |
| `PIPER_MODEL` | no | empty | Default Piper `.onnx` model path. |
| `PIPER_VOICES` | no | empty | Comma-separated `id` or `id=/path/model.onnx` voice specs. |
| `PIPER_VOICE` | no | empty | Default Piper voice ID. |
| `PIPER_LANG` | no | `en` | Piper language label. |
| `PIPER_TIMEOUT_S` | no | `60` | Piper synthesis timeout. |
| `PHONEMIZER_ESPEAK_LIBRARY` / `PHONEMIZER_ESPEAK_DATA_PATH` | internal | auto | Set by `bot/tts/kokoro.py` from `espeakng-loader` if unset; only override for custom espeak-ng installs. |
| `CUDA_VISIBLE_DEVICES` / `HIP_VISIBLE_DEVICES` / `ROCR_VISIBLE_DEVICES` | internal | empty on CPU | Managed by `bot/tts/kokoro.py` device selection. |
| `DORF_PERSONA_CONFIG` | no | `client/bot/personas.toml` | Extra TOML layered over the tracked persona defaults. |
| `DORF_PERSONA_<NAME>_<FIELD>` | no | TOML values | Per-persona env overrides for `derf`, `nic`, `summarizer` and fields `prompt`, `voice`, `model`, `timeout_s`, `max_spoken_chars`, `session_mode`, `workspace`, `label`, `temperature`, `max_tokens` (for example `DORF_PERSONA_DERF_MODEL`). |
| `PREFERENCES_DB` | no | `preferences.db` | Shared user preferences database. |
| `REMINDERS_DB` | no | `reminders.db` | Persistent reminders/timers database. |
| `NOTES_DB` | no | `notes.db` | Notes/checklist database. |
| `MODERATION_DB` | no | `moderation.db` | Moderation warnings database. |
| `VOICE_OPS_DB` | no | `voice_ops.db` | Voice controls/settings/metrics database. |
| `VOICE_RESPONSES_DB` | no | `voice_responses.db` | Voice transcript database. |
| `ADVENTURE_DB` | no | `adventure.db` | Persistent adventures database. |
| `SERVER_CONFIG_DB` | no | `server_config.db` | Per-guild config overrides (`guild_config`), language, ignore lists, opt-outs, retention settings. |
| `DORF_MIGRATION_BACKUP_DIR` | no | `client/backups/pre-migration` | Destination for pre-migration SQLite backups. |
| `DORF_SWEEP_BACKUP_DIR` | no | `backups/pre-sweep` | Destination for pre-sweep SQLite backups. |
| `LEVEL_ROLE_MAPPING_JSON` | no | empty | JSON object mapping level strings to role IDs; legacy admin changes in `xp_users.db` and per-guild `!config set level_role.<level>` take precedence (per-guild first). |
| `COMFYUI_HOST` | no | `127.0.0.1:8188` | ComfyUI host:port for image workflows. |
| `COMFY_INPUT_DIR` | no | `~/ComfyUI/input` | Writable ComfyUI input directory for attachment workflows. |
| `IMAGE_OUTPUT_DIR` | no | `output/generated-images` | Local generated-image output directory. |
| `IMAGE_TOOL_TIMEOUT_S` | no | `60` | Image tool generation timeout. |
| `IMAGE_ALLOW_DM` | no | `true` | Allow explicit `!img` image jobs in direct messages. |
| `IMAGE_ALLOW_GUILD` | no | `false` | Allow explicit `!img` image jobs in guild channels (DM-only by default). |
| `IMAGE_QUOTA_PER_HOUR` | no | contract `10` | Per-user hourly image job quota; `0` disables the hourly window. |
| `IMAGE_QUOTA_PER_DAY` | no | contract `20` | Per-user daily image job quota; `0` disables the daily window. |
| `IMAGE_QUEUE_MAX` | no | contract `20` | Bounded persistent image queue metadata size. |
| `IMAGE_JOB_TTL_S` | no | contract `3600` | Image job metadata/cancellation TTL seconds. |
| `IMAGE_HISTORY_TTL_S` | no | contract `86400` | Recent image-output history TTL seconds. |
| `IMAGE_HISTORY_MAX` | no | contract `20` | Maximum recent image outputs kept per user. |
| `IMAGE_ETA_DEFAULT_S` | no | contract `45` | Default image job ETA estimate seconds before samples exist. |
| `IMAGE_ETA_MIN_S` | no | contract `5` | Minimum image ETA estimate seconds. |
| `IMAGE_ETA_MAX_S` | no | contract `1800` | Maximum image ETA estimate seconds. |
| `IMAGE_ETA_WINDOW` | no | contract `20` | Number of recent image job durations averaged for ETA. |
| `API_MEDIA_DIR` | no | `client/output/api-media` | Shared directory for uploaded/generated API media files; relative values resolve under `client/`. Rejects symlinked directories/files. |
| `MEDIA_MAX_BYTES` | no | contract `5242880` | Maximum image attachment/output media size in bytes (5 MiB default). |
| `MEDIA_MAX_DIMENSION` | no | contract `8192` | Maximum image width/height in pixels. |
| `MEDIA_MAX_REQUEST_ATTACHMENTS` | no | contract `4` | Maximum attachment IDs accepted by `POST /api/process_query`. |
| `MEDIA_ATTACHMENT_TTL_S` | no | contract `3600` | Attachment metadata/upload lifetime used by the API. |
| `MEDIA_ATTACHMENT_MAX_PER_CALLER` | no | contract `20` | Maximum live unused attachments per caller label before HTTP 429. |
| `MEDIA_OUTPUT_TTL_S` | no | contract `3600` | Generated media metadata/file serving TTL shared by client and API. |
| `COMFY_OVERALL_TIMEOUT_S` | no | `900` | ComfyUI cog overall deadline. |
| `COMFY_RECV_TIMEOUT_S` | no | `300` | ComfyUI websocket receive timeout. |
| `MODEL_TOOL_SELECTION` | no | `1` | Truthy enables optional model-driven tool selection; `0`/false keeps regex fast path. |
| `WEB_SEARCH_TIMEOUT_S` | no | `20` | Web search tool timeout. |
| `TRANSLATE_TOOL_TIMEOUT_S` | no | `20` | Translation tool timeout. |
| `SSH_HOSTS` | no | empty | Comma-separated SSH hosts for status tools; local host is always included. |
| `SERVICE_URLS` | no | empty | Comma-separated HTTP probe URLs for service health. |
| `SSL_HOSTS` | no | empty | Comma-separated TLS targets (`host` or `host:port`). |
| `WEATHER_LOCATION` | no | empty | wttr.in query default; empty uses IP auto-detect. |
| `DOCKER_STATUS_CACHE_TTL` | no | `60` | Docker status cache seconds. |
| `DISK_CACHE_TTL` | no | `30` | Disk status cache seconds. |
| `TAILSCALE_CACHE_TTL` | no | `60` | Tailscale status cache seconds. |
| `WEATHER_CACHE_TTL` | no | `900` | Weather cache seconds. |
| `SSL_CACHE_TTL` | no | `3600` | TLS expiry cache seconds. |
| `SERVICE_HEALTH_CACHE_TTL` | no | `30` | Service health cache seconds. |
| `MEMORY_CACHE_TTL` | no | `30` | Memory status cache seconds. |
| `GPU_CACHE_TTL` | no | `15` | GPU status cache seconds. |
| `FAILED_SERVICES_CACHE_TTL` | no | `60` | Failed service status cache seconds. |
| `VOICE_RELAY_ENABLED` | no | `true` | Relay Discord text replies into voice; `!voice relay` DB override wins. |
| `VOICE_MUTED` | no | `false` | Mute voice playback/relay; `!voice mute` DB override wins. |
| `VOICE_SESSION_TTL_S` | no | `60` | Follow-up routing session TTL in seconds (also read by Whisper worker). |
| `VOICE_SPEECH_MAX_AGE_S` | no | `300` | Maximum age of queued speech in seconds. |
| `VOICE_BARGE_IN_MODE` | no | `stop_phrase_only` | `stop_phrase_only` (echo-safe) or `barge_in`. |
| `VOICE_WAKE_ALIASES_DERF` / `VOICE_WAKE_ALIASES_NIC` | no | empty | Extra comma-separated wake names per persona. |
| `VOICE_LANGUAGE` | no | `en` | Read-only reported voice language setting. |
| `LOG_FORMAT` | no | `text` | `text` or `json` structured logs with request IDs. |
| `LOG_LEVEL` | no | `INFO` | Python logging level (`CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`, `NOTSET`). |

## Per-guild runtime config (`server_config.db`)

`!config` (Derf) and `#config` (Nic) manage `guild_config` rows for the current
guild and require Manage Server. `config show` reports the effective value with
`source: env` or `source: guild`; `config set <key> <value>`, `config clear
<key>`, `config reset [key|all]`, `config get <key>`, and `config keys` manage
overrides. Env values below remain the fallback for the configured `GUILD_ID`
guild and legacy single-server installs; an unconfigured guild with no row gets
no silent feature or env-channel enablement.

| Key | Default / env fallback | Notes |
|---|---|---|
| `chat_channel_id` | `CHAT_CHANNEL_ID` | Text channel for voice relay/transcript and schedule delivery. |
| `voice_channel_id` | `VOICE_CHANNEL_ID` | Voice channel the bots join/listen to. |
| `prestige_role_id` | `PRESTIGE_ROLE_ID` | Role granted after prestige (`clear` restores fallback). |
| `level_role.<level>` | `LEVEL_ROLE_MAPPING_JSON` / constants | Per-level role ID; `level_roles` accepts a JSON object for all levels. |
| `features.<name>` (`leveling`, `emoji`, `faction`, `metrics`, `quotes`, `macros`, `schedules`) | enabled for configured/legacy guild | Boolean (`on/off/true/false/yes/no/1/0`); other guilds default off. Aliases include `features.xp` -> `features.leveling`. |
| `xp_cooldown_seconds` | `XP_COOLDOWN_SECONDS` (`10`) | Whole seconds 0–86400 (`0` disables the cooldown). |
| `retention.<type>` (`bot_usage`, `weekly_metrics`, `emoji_daily`, `emoji_daily_user`, `quotes`, `macros`) | global `retention_settings` / defaults (`90/365/180/180/0/0`) | Whole days 0–3650 (`0` keeps forever); per-guild override wins over global `!retention`. |
| `image_allow_guild` | `IMAGE_ALLOW_GUILD` (`false`) | Boolean; other guilds default off without an explicit row. |
| `image_allow_dm` | `IMAGE_ALLOW_DM` (`true`) | Boolean. |
| `image_quota_per_hour` / `image_quota_per_day` | `IMAGE_QUOTA_PER_HOUR` (`10`) / `IMAGE_QUOTA_PER_DAY` (`20`) | Whole numbers 0–100000 (`0` disables that window). |

Config mutations validate values and bump a shared revision row so both bot
processes refresh immediately; audit logs record actor/guild/key only, never raw
values. `server_config.db` is included in `just backup`; data-admin reset/export
does not modify its config rows.

## API (`api/.env`)

| Variable | Required | Default | Notes |
|---|---|---|---|
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` / `REDIS_PASSWORD` | password yes | `localhost` / `6379` / `0` / empty | Must match `client/.env`; `init-env` generates/enforces shared password. |
| `DORF_API_TOKEN` | recommended | empty | Legacy desktop token; also checked against root `.env` by preflight. |
| `DORF_CLIENT_TOKENS` | no | empty | Named client tokens/labels: JSON object `{"label":"token"}`, list of `"label:token"` / objects, or comma list. Labels `[A-Za-z0-9._-]{1,64}`. |
| `DORF_TAILSCALE_LOGIN` | for Android | empty | Exact Tailscale Serve login allowed to call the API; enables Tailscale caller label. |
| `RESPONSE_MAX_WAIT_S` | no | `125` | HTTP long-poll wait for `/api/fetch_response`. |
| `RESPONSE_TTL_S` | no | contract `3600` | Result response TTL seconds. |
| `REQUEST_STAGE_TTL_S` | no | contract `3600` | Unified stage key TTL seconds. |
| `REQUEST_CANCEL_TTL_S` | no | contract `600` | Cancellation marker TTL seconds. |
| `PET_TTS_TTL_S` | no | contract `600` | Pet TTS result/marker TTL seconds. |
| `PET_TTS_ERROR_TTL_S` | no | contract `600` | Pet TTS failure marker TTL seconds. |
| `REQUEST_HISTORY_TTL_S` | no | contract `3600` | Request history entry/index TTL seconds. |
| `REQUEST_HISTORY_MAX` | no | contract `100` | Maximum history entries; overflow trimmed oldest-first. |
| `CLIENT_RATE_LIMIT_PER_MINUTE` | no | contract `60` | Per-caller fixed-window limit; `0` disables. |
| `CLIENT_RATE_WINDOW_S` | no | contract `60` | Rate-limit window seconds. |
| `CLIENT_QUEUE_LIMIT` | no | contract `4` | Per-caller queue cap; `0` disables per-client cap. |
| `ADMISSION_RETRY_AFTER_MIN_S` / `ADMISSION_RETRY_AFTER_MAX_S` | no | contract `1` / `30` | Bounds for adaptive `Retry-After` (computed against the target source queue depth/limit). |
| `REQUEST_EVENT_MAX` | no | contract `256` | Maximum retained SSE events per request. |
| `REQUEST_EVENT_TTL_S` | no | contract `3600` | SSE event log/sequence TTL seconds. |
| `STREAM_HEARTBEAT_S` | no | contract `15` | Idle SSE comment heartbeat interval seconds. |
| `STREAM_MAX_WAIT_S` | no | contract `125` | Maximum lifetime of one SSE stream before a `stream_timeout` error. |
| `STREAM_POLL_S` | no | `0.25` | Redis event/state poll interval for SSE streams. |
| `API_MEDIA_DIR` | no | `client/output/api-media` | Shared image media storage directory (relative paths resolve under `client/`; uploads/generated copies are written atomically as `0600`, and symlinks/path escapes are rejected). |
| `MEDIA_MAX_BYTES` / `MEDIA_MAX_DIMENSION` | no | contract `5242880` / `8192` | Image size/dimension validation limits for uploads and serving. |
| `MEDIA_MAX_REQUEST_ATTACHMENTS` | no | contract `4` | Maximum attachment IDs per `process_query` request. |
| `MEDIA_ATTACHMENT_TTL_S` | no | contract `3600` | Uploaded attachment key/file lifetime; expired keys return HTTP 404/422. |
| `MEDIA_ATTACHMENT_MAX_PER_CALLER` | no | contract `20` | Per-caller attachment count bound; excess uploads return HTTP 429 `attachment_limit`. |
| `MEDIA_OUTPUT_TTL_S` | no | contract `3600` | Generated media metadata TTL; unsaved files are swept after expiry. |
| `METRICS_ENABLED` | no | `false` | Set truthy (`true`/`1`/`yes`/`on`) to expose optional `GET /metrics`; disabled otherwise (404). |
| `METRICS_TOKEN` | no | empty | Optional Bearer/`X-Metrics-Token` token for `/metrics`, compared in constant time and separate from pet tokens. |
| `DORF_ADMIN_TOKEN` | no | empty | Dedicated token for `/api/admin/*`; ordinary pet/desktop tokens are rejected. Unset disables admin routes (503). |
| `WHISPER_URL` | no | empty | Optional Whisper HTTP health component. |
| `LMSTUDIO_URL` / `LM_STUDIO_URL` / `LMSTUDIO_HOST` / `LLM_HOST` | no | empty | Optional LM Studio model endpoint health probe; first non-empty value wins. |
| `TTS_PROVIDER` | no | contract `kokoro` | Adds provider name for optional TTS health lookup. |
| `AUDIO_OUTPUT_DIR` | no | `output` | Shared with client; API purges `pet-speech/` WAVs here. |
| `LOG_FORMAT` | no | `text` | `text` or `json`. |
| `LOG_LEVEL` | no | `INFO` | Python logging level. |
| `DORF_API_VERSION` / `DORF_VERSION` / `API_VERSION` / `APP_VERSION` | no | contract version | Runtime version override reported by version/health endpoints. |
| `GIT_SHA` / `DORF_GIT_SHA` | no | auto-detected | Git SHA override reported by health/version endpoints. |

## TTS and dependency notes

`just tts-deps` (from `client/`) installs Kokoro into the Poetry environment on
Arch/ROCm using the system ROCm PyTorch build and pinned manual packages. It
bypasses Poetry because `misaki` declares `Python <3.13` and letting pip or
Poetry resolve `torch` can replace the system build or downgrade `numpy`.
`client/poetry.toml` enables `system-site-packages = true`, so the Poetry
environment sees system packages and cannot fully own or lock this stack; a
recreated environment loses Kokoro until `just tts-deps` is run again. CI does
not install Kokoro; `just doctor` / `check` reports a warning when the optional
import is unavailable. See [voice-pipeline.md](voice-pipeline.md).
