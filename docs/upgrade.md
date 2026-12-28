# Upgrade, migration, and rollback runbook

This runbook covers a code upgrade of a running local DORF deployment,
including SQLite schema migrations, Redis queue format changes, client
packages, and rollback boundaries. It pairs with the ordered migration ledger
(`client/bot/migrations.py`, `!dbstatus`, pre-migration backups) and the backup
gate in `client/bot/db.py`. For incidents use [runbook.md](runbook.md); for
environment values see [environment.md](environment.md).

## 1. Prepare and back up

1. Read `CHANGELOG.md` and this runbook; note whether the release changes
   SQLite migrations, Redis queue payload formats, API contracts, or client
   builds. Check current version with `python3 scripts/version.py show` and
   service health with `just status` / `just check`.
2. Back up the whole stack **before** stopping or changing anything:

   ```sh
   just backup /path/to/backup-parent   # default: backups/dorf-<timestamp>
   ```

   Verify the backup directory contains `manifest.json`, expected SQLite files
   (including `chat_history.db`, `voice_responses.db`, `voice_ops.db`,
   `server_config.db`, `adventure.db`, `preferences.db`, `reminders.db`,
   `notes.db`, `moderation.db`, and legacy DBs) and `redis_backup: true` when
   Redis covers queue state. `just backup` reports a warning if Redis could
   not be snapshotted; decide whether queue/state loss is acceptable or stop
   Redis and archive its volume/RDB before continuing. Keep a copy outside the
   checkout if possible.
3. Record the current commit/tag and copy `client/.env`, `api/.env`, root
   `.env` (mode 600) for the rollback window. Do not commit them.
4. Review pending migrations before changing code:

   ```sh
   !dbstatus                  # Discord admin: ledger, pending, latest backup
   # Or inspect offline on a copy of client/ using the migration helpers/tests.
   ```

   Existing populated databases are backed up automatically under
   `client/backups/pre-migration/` (`DORF_MIGRATION_BACKUP_DIR` overrides)
   before a pending migration runs. The backup gate refuses to migrate if the
   backup fails; fix disk/permissions before retrying. Migrations are ordered,
   checksummed, and recorded in `schema_migrations`; never edit the ledger.

## 2. Stop the stack and drain or checkpoint queues

Stop producers/consumers before replacing code or changing payload formats.
Use the workflow that owns the processes:

- **Launcher:** from the repository root or `client/`, `just stop` (or
  `just down` in the root) stops checkout processes and this checkout's Compose
  containers; Redis volume stays. Use `just stop --apps-only` to leave
  Redis/Whisper running if you intentionally preserve them. Root and client
  `just` recipes now call the same `client/scripts/manage_stack.py`
  implementation; `just restart` is a full restart from either directory
  (use `just restart --apps-only` for app-only restarts). The legacy
  `client/startup`/`client/kill`/`client/restart` scripts warn and delegate.
- **systemd user units:** `systemctl --user stop derfbot.service
  derf-whisper-worker.service dorf-api.service`. Do not mix systemd and the
  launcher. Confirm no leftover processes before upgrade. Re-run
  `client/just install-services` after upgrading to refresh hardened unit
  templates; follow logs with `just logs [component]` (or `journalctl --user
  -u <unit>` in systemd mode) and add optional caps like `MemoryMax=2G` via
  `systemctl --user edit <unit>`.

Queue/format notes:

- **Source/priority queues (R5):** `response_queue` remains the Discord text
  queue and still accepts legacy pet jobs from older APIs; new API versions
  route Android to `response_android_queue`, desktop to
  `response_desktop_queue`, and quick checks to `pet_check_queue`. Each queue
  has its own bound, readiness key (`worker_ready:<queue>`), and single
  consumer task. Do not delete or manually drain pet jobs already sitting on
  `response_queue`: the upgraded worker serves them by their `source` field
  until they drain. Queue payload JSON and result keys
  (`pet_result`/`pet_response`/`response`) are unchanged.
- Redis queues use JSON payloads for text/voice/pet jobs. Older speech
  entries used pipe-delimited payloads; current workers/decode paths accept
  them, but rolling back to an older worker expects pipe-delimited entries.
- Before a release that changes queue payloads, legacy speech queues should
  be drained with Discord input paused, and in-flight work completed or
  dead-lettered. Do not run competing consumers or a second bot/Whisper worker
  to "help drain": each speech queue assumes a single consumer, and
  `whisper_worker.py` enforces a singleton lock.
- Preserve `whisper_inflight_queue`, `voice_response_progress:*`,
  `voice_dispatch_pending:*`, and `whisper_worker_lock` only as appropriate
  for the new version. The worker lease/lock TTLs recover crashed workers;
  stale locks should expire rather than be deleted while a worker is alive.
- Redis state is mostly short-lived, but request submission/idempotency keys,
  request history, voice transcripts (SQLite), and request stages may be
  visible to clients during the window. Decide explicitly whether to keep
  Redis data (default) or clear only documented keys; never `FLUSHALL` a live
  deployment without a backup.

## 3. Upgrade order

Follow this order to keep compatibility during the transition (also see
`api/README.md` and `client/README.md`):

1. **Environment and dependencies (no services running):** Update checkout to
   the target tag/commit. Run `just validate-env` to review new/required
   variables; add them to existing `.env` files (never clobber shared secrets;
   keep `REDIS_*` and `DORF_API_TOKEN` parity). Run `just deps-check` and
   `poetry check --lock` in `client/` and `api/`, then `poetry install` in both
   projects (or `just setup` for a fresh checkout). On Arch/ROCm where TTS is
   used, run `client/just tts-deps` after installing/upgrading the Poetry
   environment so Kokoro remains importable; remember `system-site-packages`
   makes that stack manual/fragile (see [environment.md](environment.md)).
2. **Shared contract and API version:** `shared/contract.json` is loaded by
   both API and client; ensure `python3 scripts/version.py check` passes.
   Start Redis/Whisper first if stopped (`client/just redis-up` /
   `client/just whisper-up`), then update the **bot and Whisper worker
   together** because they share room/request timestamp and voice routing
   formats. Start the API after the bot worker is ready (new API checks worker
   readiness before accepting text jobs; bot worker enforces tool permissions
   and stage formats). For source queues, the new worker must start before
   the new API: it publishes
   `worker_ready:response_queue`, `worker_ready:response_android_queue`,
   `worker_ready:response_desktop_queue`, and
   `worker_ready:pet_check_queue`, while still consuming old pet jobs from
   `response_queue`. The old API continues to work against the new worker;
   the new API against an old worker rejects new pet submissions with
   `worker_offline` until the new source queues are consumed.
3. **Start and verify the bot/worker/API:**
   `just up` (launcher) or `systemctl --user start derfbot.service
   derf-whisper-worker.service dorf-api.service` plus `just ready 30` and
   `just status`. Watch the startup log for `sqlite migration report`:
   pending migrations run before bots connect; failures stop startup with a
   nonzero exit and leave the pre-migration backup.
4. **Verify data and queues:** Run `!dbstatus` (all DBs up to date, latest
   pre-migration backups), `!health`/`just check` (all required source worker
   heartbeats, TTS, queues, dead letters), and API `/docs` + `/health` +
   `/version`. `just check` must show `response_queue`,
   `response_android_queue`, `response_desktop_queue`, and `pet_check_queue`.
   Process or purge any dead letters explicitly.
5. **Clients (Android/Godot):** API/server changes are deployed first. Rebuild
   or install the matching Android APK and Godot export (`just export`) when
   the release includes client changes. The batch 13 Android app migrates
   legacy single pending requests and flat history into the per-server outbox
   and default conversation thread on first write and keeps the server memory
   session as that thread’s `session_id`; drafts, queued pending work,
   attachment IDs and thread bindings are preserved. Attachment upload and
   result-media endpoints (`/api/attachments`, `/api/media/<id>`) must be
   deployed before clients use images; older servers continue to work for
   text and threads. On Android, if the server URL changes, review before
   restoring draft/retry. Backup JSON includes conversations/media references,
   not local image bytes. Godot reads the API base
   URL/token from the environment (`DORF_API_URL`, `DORF_API_TOKEN`); see
   [README.md](../README.md), [android-app/README.md](../android-app/README.md).
   The API keeps legacy endpoints (`/api/fetch_response`,
   `/api/pet/status`, etc.) and advertises capabilities via `/api/version`;
   clients feature-gate new behavior.
6. **Validation commands:**

   ```sh
   just lint
   bash scripts/verify.sh client-test api-test script-test
   python3 scripts/version.py check
   python3 scripts/deps_check.py
   python3 scripts/security_scan.py
   just ready 30
   just status
   # Optional after a client build:
   bash scripts/verify.sh godot
   ANDROID_HOME=/opt/android-sdk bash scripts/verify.sh android
   ```

   For disposable Redis integration checks use `scripts/run-redis-tests.sh`
   from `client/` and `api/`; never point tests at the live stack.

## 4. Rollback boundaries

Decide before upgrading which boundary applies:

| Boundary | What is safe | What requires action |
|---|---|---|
| Before migrations run | Stop new services, restore previous checkout/commit, start services normally. Redis queue data may be newer/older than code; drain legacy/format-sensitive queues before downgrading. | None beyond restarting; keep backups. |
| After code upgrade, before migrations | If startup failed before applying migrations/completing writes, revert checkout, reinstall dependencies, start old version. Verify pre-migration backup was not consumed/needed. | If new code wrote incompatible Redis keys/payloads, drain/clear only those keys' documented TTLs/queues. |
| After SQLite migration | Migrations are one-way (no automatic down migrations). Old code may run on the migrated schema only if columns/indexes are backward compatible; if unsure, do not downgrade in place. | Stop stack, restore pre-migration backup(s) with `just restore <backup-dir>` (prompt confirms; stop first; SQLite/Chroma only; Redis restore is printed/manual) or restore the pre-upgrade full backup. Restore **all** DBs from the same timestamp to keep cross-DB consistency. |
| After Redis queue/format change | New workers tolerate legacy speech payloads; old workers do not tolerate new JSON speech payloads. Keep new worker/bot deployed or drain affected queues with Discord input paused before rolling back workers. | Drain `audio_queue`, `audio_nic_queue`, `playback_queue`, `playback_nic_queue`, `whisper_queue`/inflight, and voice-response/control queues; restart old bot + Whisper worker together. |
| After source-queue rollout (R5) | New worker tolerates pet jobs on legacy `response_queue` and new source queues; old API works with new worker. Do not run old and new bot processes together (single consumer per queue). | Roll back the **API first** if needed: old API routes pet work back to `response_queue`, which the new worker still drains. If rolling back the **bot worker**, first stop the new API or accept `worker_offline` for new source queues, let the upgraded worker drain `response_android_queue` and `response_desktop_queue` (and their inflight lists), then switch back to the old bot; old worker consumes `response_queue`/`pet_check_queue`/`pet_tts_queue` and can serve any remaining legacy pet jobs on `response_queue`. Keep any queued `pet_check_queue` quick checks on the new or old worker; payload format is unchanged. |
| After media contract rollout (A14/T6) | New API/worker accept legacy jobs without `attachments`; old clients ignore the new `media` result field. Set the same `API_MEDIA_DIR` for API and bot; both default to `client/output/api-media`. | Stop new API/worker, revert checkout; new `api_attachment:*`/`api_media:*` keys expire via TTL and `client/output/api-media` files can be removed manually after confirming no clients need them. Old clients/API never require media keys. |
| After client release | API is backward compatible for deployed clients; Android server-bound saved state and Godot `user://` state remain. | Reinstall previous APK/export or revert server; use `/api/version` to check contract compatibility. Do not downgrade the API while leaving clients requiring new capabilities without checking `/api/version` flags. |

Restore procedure (when restoring SQLite/Chroma from a backup):

1. Stop all services (`just stop`/`just down` or systemd stop) and confirm no writers. `just doctor` reports the active workflow and matching log command; `just logs` follows the correct source.
2. `just restore <backup-dir>`; confirm the printed restored file list.
   Redis restore: stop Redis, deploy the backup RDB/volume as instructed by
   `scripts/backup.py`, then start Redis. This forfeits queue state since the
   snapshot.
3. Start Redis/Whisper, bot/worker, then API; check migrations/ledger and
   health (`just status`, `!dbstatus`, `!health`). Verify sample data and
   request flow before reopening clients.

## 5. Post-upgrade checklist

- [ ] `just backup` completed before changes and retained outside checkout.
- [ ] `just validate-env`, `just deps-check`, `poetry check --lock` passed.
- [ ] Bot and Whisper worker restarted together; API started after worker readiness.
- [ ] Startup migration report clean; `!dbstatus` shows no pending migrations/checksum errors.
- [ ] `just status`/`just check` clean; no unexpected dead letters; TTS readiness OK (if configured).
- [ ] Smoke test: Discord text `!ping`/question, voice join/test if used, pet API query/result/TTS (Godot/Android), `/api/health`, `/api/version`.
- [ ] Media smoke (optional): upload a PNG with `POST /api/attachments`, submit with `attachments`, fetch `/api/media/{id}`, delete unused attachment; verify `API_MEDIA_DIR` is writable and shared by API/client if generated images are served.
- [ ] Old `client/backups/pre-migration`/sweep backups pruned only after verification window.
