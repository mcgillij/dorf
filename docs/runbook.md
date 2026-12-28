# Operations runbook

Use this symptom → checks → recovery guide for the local DORF stack. Commands
assume the repository root unless marked `client/` or `api/`. For upgrades and
migrations, use [upgrade.md](upgrade.md). For the complete environment
reference, see [environment.md](environment.md).

## First response

```sh
just doctor          # env files, prerequisites, optional Kokoro, launcher-vs-systemd workflow + log command
just status          # API deep health + local process/container status; non-zero on unhealthy
just check           # stack sanity check (Redis, Whisper, model, processes, API/Redis)
just logs all --lines 200 --since "30 min ago"
```

Logs: `just logs [all|apps|bot|worker|api|redis|whisper|containers]` detects
whether the stack runs under the manage_stack launcher or systemd user units
and follows the launcher files, `journalctl --user`, or `docker compose logs`
accordingly. Use `--lines N` and `--since` (journal/Compose) to inspect recent
output; `just doctor` prints the matching command for the detected workflow.
`client/just up-logs`, `bot-logs`, `worker-logs`, and `docker-logs` remain
aliases. Logs redact prompts/audio/attachment payloads and include request IDs.
`LOG_FORMAT=json` emits one JSON object per line. For UI-only work without a
stack, `just mock-api` runs the in-memory mock API.

## Symptom table

| Symptom | Checks | Recovery |
|---|---|---|
| `just up` fails during startup | `just validate-env`, file permissions (`stat -c '%a' .env client/.env api/.env`), ports, `just doctor` | Run `just init-env` for missing files/secrets (never overwrite filled values), `chmod 600` the three `.env` files, fix required keys/IDs/parity, re-run `just up`. Verify no stale launcher or systemd process is running (`client/just status` / `just up` refuses foreign PIDs). |
| `just status`/`/api/health` reports 503 or `redis: false` | `docker compose -f client/docker-compose.yml ps`; `docker compose logs redis`; `just check` | Start Redis with `client/just redis-up` (Compose `--wait`), confirm `REDIS_HOST/PORT/DB/PASSWORD` match in `client/.env` and `api/.env`, restart API (`just up` or `just restart`). Redis volume persists data; do not delete it unless intentionally resetting queues/state. |
| API returns 503 `queue_unavailable` | API logs for Redis errors; `docker compose logs redis`; `just status` | Redis is down/unreachable or auth mismatched. Fix Redis and parity, then retry. Callers can retry safely with the same `Idempotency-Key`. |
| API returns 503 `worker_offline` or `/api/pet/status` says reply worker unavailable | `just status` (worker heartbeat ages), `!health`/`#health` in Discord, `client/just worker-logs`, `bot-logs` | Start/restart the bot process (`just up` or `just restart`). Required heartbeats are `worker_ready:response_queue`, `worker_ready:response_android_queue`, `worker_ready:response_desktop_queue`, and `worker_ready:pet_check_queue` from Derf (plus `response_nic_queue` readiness where used). Check for a crashed bot loop or `derfbot.py` token/login error. During an upgrade, start the new bot before the new API; a new API against an old bot reports these queues offline. Do not start a second bot process: every queue assumes a single consumer. |
| API returns 429 `rate_limited` or 503 `queue_full` | Response headers `Retry-After`, `X-Queue-Depth`, `X-Queue-Limit`, `X-RateLimit-*`; `!health` or `GET /api/health` queues | Wait for retry window/adaptive retry; inspect long-running model/worker jobs. Tune `CLIENT_RATE_LIMIT_PER_MINUTE`, `CLIENT_QUEUE_LIMIT`, or queue limits in the shared contract only with tests; never raise limits to hide a stuck worker. |
| `/api/health` says `degraded` with `dead_letters` | `!health`, `!deadletters [whisper|response|speech|all]` (Discord admin) or `GET /api/health` dead-letter counts | Inspect bounded dead-letter entries for reasons. Requeue with `!deadletters requeue <queue> <index|all>` after fixing the cause; purge bad entries with confirmation when unrecoverable. Legacy `whisper_dead_queue` entries may need purge/requeue. Do not blindly requeue malformed jobs. |
| Whisper/voice replies never arrive | `client/just logs`; `!health`; `whisper_worker_lock` owned by live worker? Check Whisper HTTP: `curl -fsS http://127.0.0.1:9191/`; `WHISPER_URL`; `USER_AUDIO_DIR` writable; `client/just whisper-up` | If Whisper container down: `client/just whisper-up`/`down` then start. If `whisper_worker` not running, start stack. If lock stuck from dead worker, TTL expires (~90s) or remove only after confirming no live worker. If audio capture/Discord voice missing, see Discord voice row. |
| TTS fails or pet/voice is silent | `!health` TTS ready/error, `GET /api/health` `components.tts`, `!tts`? `just doctor` optional Kokoro, `client/just bot-logs`, provider env (`TTS_PROVIDER`, `PIPER_*`, `TTS_FALLBACK_PROVIDER`) | For Kokoro: run `client/just tts-deps` on the Arch/ROCm host, then restart workers. For Piper: verify `PIPER_BIN`, model path, voice IDs. Check `tts_error:<provider>` message and `pet_tts_error:<id>`. If provider is optional/unavailable, configure a fallback or use Piper. Speech text still works when audio fails. |
| Discord bot offline or commands not responding | `just logs`/`bot-logs` for login/intents; `discord_heartbeat:<bot>` TTL in `/api/health`; tokens and IDs in `client/.env`; Discord Developer Portal intents | Fix tokens/intents (Message Content, Server Members, Presence, Voice), required channel IDs (`VOICE_CHANNEL_ID`, `CHAT_CHANNEL_ID`, `GUILD_ID`), restart bot. Only one bot process should run. Check `OWNER_DISCORD_ID` for diagnostics permission errors. |
| Bot responds to text but voice join/listen/playback broken | `!voice status`, `!check_bots`, `client/just up-logs`, Discord permissions (Connect/Speak/View Channel), `CAPTURE_PERSONA`, `VOICE_BARGE_IN_MODE`, audio devices/FFmpeg/PortAudio | Rejoin with `!voice leave` then `!voice join` (or restart bot); verify both bots have channel permissions and non-bot listeners. Confirm FFmpeg and PortAudio installed. If echo causes false stops, keep `VOICE_BARGE_IN_MODE=stop_phrase_only`; use `!voice pause/resume/mute/unmute/relay`. For chunks out of order, check `PLAYBACK_ORDER_GAP_TIMEOUT_S`. |
| Model answers empty/timeout | LM Studio process/model loaded; `LMSTUDIO_URL`/`LLM_HOST` probe in `/api/health`; `bot-logs` for `llm_failed`/timeout; `LLM_TIMEOUT_S`, `LLM_MAX_CONCURRENCY`, persona config (`DORF_PERSONA_CONFIG`, `DORF_PERSONA_*`) | Start/reload LM Studio model on its local server; reduce concurrency if overloaded; verify persona model/timeout settings with `!persona show`/`!health`; restart bot after persona env changes. The worker has one bounded deadline and falls back when tools fail. |
| Android connection fails | Phone on tailnet; `tailscale serve status`; `tailscale serve --bg --https=443 --set-path=/dorf http://127.0.0.1:8100`; `DORF_TAILSCALE_LOGIN`; `python3 android-app/preflight.py https://host/dorf`; API `/api/health` | Confirm Serve listener/path and exact login in `api/.env`, restart API, confirm desktop `DORF_API_TOKEN` still set if used. In Android **Connection → Test** and Saved Server URL; clear/re-save URL only after checking destination (saved work is server-bound). If background replies or dictation do not work, check Android app permissions for notifications (`POST_NOTIFICATIONS`, Android 13+) and microphone (`RECORD_AUDIO`) in system settings; opening the app clears reply notifications. For image attachments or QR scanning, check camera access (`CAMERA`) and that the server exposes `/api/attachments` and `/api/media/<id>`. |
| Android local data or appearance | In Android **Local data**, review counts/sizes, export/import a JSON backup through the system document picker, clear audio cache or prune orphans, cycle System/Light/Dark appearance, or clear all local data. Attachments and cached result images are stored privately per server (images expire after 24h and refresh on demand); backup JSON keeps conversation/history metadata but not local image files. |
| Android image/media or threads issues | Check attachment chip/upload status, server `/api/attachments` response (`attachment_id`, `media_id`, `expires_at`), and result `media` fields; open the conversation list to switch/rename/delete threads; verify each thread sends its own `session_id`. | Limited to 4 images per prompt and 2MB compressed uploads (resized to 1600px). Failed uploads/requests persist uploaded IDs for retry; 404 media removes the stale cache and shows unavailable. Upload failures on older servers report the missing endpoint (HTTP 404). |
| Android background completion | With requests acknowledged in the outbox, backgrounding starts a foreground monitoring notification that follows queued accepted requests; Android may restrict long background work under battery optimization. Reopen the app to resume in-app polling; replies are saved locally and deep-linked from the notification. Playback also posts a media-style notification with pause/resume/stop on the `playback` channel while the app owns playback. |
| API `/docs` or `/openapi.json` unavailable | API process running; port `8100`; reverse proxy path (`/dorf/docs` if mounted under Serve); logs | Start API (`just api-watch` in dev or `just up`), confirm URL/path on proxy. OpenAPI schema is generated from FastAPI models; see [api/README.md](../api/README.md). |
| SQLite `database is locked` or migration failure | `!dbstatus`, bot logs `sqlite migration report`, disk space, lingering SQLite connection/lock, `schema_migrations` ledger | Stop bots/worker, inspect `!dbstatus`/migration error. Migrations are ordered/checksummed and back up populated DBs under `client/backups/pre-migration/` (`DORF_MIGRATION_BACKUP_DIR`). Restore the pre-migration backup if needed (see [upgrade.md](upgrade.md)); never edit `schema_migrations` by hand. Ensure only one bot process and WAL enabled. |
| Disk fills up (audio/logs/backups) | `du -sh client/user_audio client/output client/logs client/backups`; retention settings; `!sweep preview` | WAV cleanup runs hourly for `USER_AUDIO_DIR` using `USER_AUDIO_RETENTION_HOURS`; pet WAV sweep uses TTLs; logs rotate at 50 MiB keeping one previous. Use `!sweep` (admin) with preview/backups for DB retention; archive/remove old backups according to operator policy; tune retention env/config. |
| Secret leaked or suspicious file | `python3 scripts/security_scan.py`, `git ls-files` for `.env`/keys, review logs | Rotate Discord tokens, Redis password, `DORF_API_TOKEN`, `DORF_CLIENT_TOKENS`, Tailscale keys immediately. Remove secret from git index/history, update `.env` files on all hosts, re-run scanner. Never commit `.env`. |

## Component-specific recovery notes

- **Launcher vs systemd:** do not run `just up` while systemd user units are
  enabled (they will fight over processes). `just doctor` and `just status`
  report the detected workflow; `just logs` selects launcher files or
  `journalctl --user`/`docker compose logs` and refuses an ambiguous mixed
  state. Stop the other workflow first: `just stop` (or
  `just stop --apps-only`) for launcher processes, or `systemctl --user stop
  derfbot.service derf-whisper-worker.service dorf-api.service`. For systemd
  logs use `just logs bot`/`worker`/`api` or
  `journalctl --user -u <unit> --since "30 min ago"`. Units are installed
  hardened (private tmp, strict read-only system, `UMask=0077`, restricted
  address families, 35 s stop timeout, optional `.env` file); add optional
  limits such as `MemoryMax=2G` with `systemctl --user edit <unit>`. Re-render
  units after moving the checkout with `client/just install-services`. The old
  `client/startup`, `client/kill`, and `client/restart` shims warn and delegate
  to `manage_stack.py`.
- **Redis queue recovery:** preserve the Redis volume. To inspect queues
  without mutating, use `docker compose -f client/docker-compose.yml exec redis
  redis-cli -a "$REDIS_PASSWORD" --no-auth-warning LLEN response_queue` (also
  check `response_android_queue`, `response_desktop_queue`,
  `pet_check_queue`, and `pet_tts_queue`). Use `/api/requests/{id}/cancel` or
  `!deadletters` rather than manual `DEL`/`LPOP`. Queue format changes and
  source-queue rollbacks require draining before rollback; see
  [upgrade.md](upgrade.md).
- **Backups/restore:** `just backup [dir]` writes a timestamped directory with
  SQLite online snapshots, Chroma SQLite, and Redis RDB when available plus
  `manifest.json`. `just restore <dir>` restores SQLite/Chroma (prompts on a
  terminal; stop the stack first); Redis restore is explicit/manual as printed.
  Verify restore into a copy or confirm manifest/hashes before swapping live data.
- **Android/Godot client issues:** confirmed text responses but missing audio
  usually means client-side cache/playback; use Replay and check `/api/tts/{id}`
  status headers (`X-Dorf-TTS-State`). Reinstall/rebuild from `android-app/` or
  re-export with `just export`. Ensure API version/capabilities are compatible
  (`/api/version`), and Tailscale Serve uses the correct base path. See
  [android-app/README.md](../android-app/README.md) and [README.md](../README.md).
- **Image media/attachments:** check `API_MEDIA_DIR` (default
  `client/output/api-media`) is writable by both API and bot, not a symlink,
  and has free space; `GET /api/media/{id}` returns 404 after TTL expiry, purge,
  or deletion, and 503 (`media_unavailable`) when Redis/media storage fails.
  Model prompts receive attachment metadata markers only (no pixel/vision
  inspection or absolute paths).
- **Optional ComfyUI/image tools:** verify `COMFYUI_HOST` reachable and
  `COMFY_INPUT_DIR` writable; missing workflow JSON produces an actionable
  response and is not a core stack failure. See `client/README.md`.
