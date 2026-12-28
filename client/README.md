# DORF client

Follow the [checkout setup](../README.md#set-up-a-checkout) and copy
`.env.example` to `.env` in this directory. The bot and Whisper worker read
this file. Exported variables take precedence.

## Slash and hybrid commands

High-value commands are hybrid (`discord.ext.commands.hybrid_command` with
`discord.app_commands` metadata) while the original prefix commands and
aliases remain supported during the transition. Derf still uses prefix `!`
and Nic uses `#`; the same commands also appear as `/name` in Discord's slash
command picker once each bot application is invited with the
`applications.commands` OAuth scope. An existing invite can be updated by
re-running the OAuth2 URL generator with scopes `bot` and
`applications.commands` and the same permissions; prefix commands continue to
work without it.

Both bots register hybrid commands on their command tree and sync once in the
background after extensions load on the first `on_ready`. Startup and voice
work are not blocked, gateway reconnects do not trigger duplicate syncs, and
global changes can take time to propagate in Discord. For development or
smoke checks, set `SLASH_SYNC_GUILD_ID` to a server ID for immediate
guild-scoped sync (`0`/empty keeps global sync). A failed sync is logged as
`slash.command_sync_failed` and leaves prefix commands available; restart the
bot to retry. `!help`/`#help` and `/help` mark hybrid commands with their
slash equivalent.

Hybrid commands keep their permission/guild checks, cooldowns, confirmation
buttons and existing response text. Interactive slash responses are deferred
when slow work (model calls, reports, moderation DMs) needs more than the
initial interaction window; prefix responses remain unchanged. Autocomplete
and choices cover the IDs, keys, languages, dice notations, report filters,
durations and subcommands used by the commands, bounded to 25 suggestions and
backed by local caches/stores without extra network calls.

Hybrid commands include utility/admin/status commands (`help`, `ping`,
`about`/`version`, `uptime`, `health`/`status`, `check_bots`, `voices`,
`summarize`, `errors`, `roll`/`r`),
per-server config and retention (`config`, `ignore_channel`,
`ignore_category`, `unignore`, `ignored`, `privacy`/`tracking`, `retention`,
`sweep`), preferences/language/memory (`timezone`, `units`, `language`/`lang`,
`prefs`, `memory`, `reset`/`newchat`), quotes (`quote`/`q`, `addquote`/`aq`,
`listquotes`/`lq`, `searchquote`/`sq`, `deletequote`/`dq`,
`pinquote`/`pin`, `unpinquote`/`unpin`), macros (`addmacro`, `showmacro`,
`editmacro`, `delmacro`, `listmacros`), polls (`poll`/`p`), reminders
(`remind`, `reminders`/`remindlist`, `unremind`/`remindcancel`), notes/lists
(`notes`/`note`, `lists`/`checklist`/`todo`), moderation (`warn`, `warnings`,
`delwarn`, `clearwarnings`, `timeout`, `kick`, `purge`, `ban`), leveling
(`profile`, `rank`, `leaderboard`/`lb`, `prestige`, `adminxp`, `levelrole`,
`reassign_all_roles`), emoji stats (`emojistats`, `emojitop`, `emojidaily`,
`emojirange`, `emojileaderboard`), metrics reports (`metrics`/`metric_events`,
`activity_over_time`, `top_users`, `channel_breakdown`, `command_usage`,
`weekly_summary`, `command_trends`, `emoji_usage`, `emoji_trends`), factions
and wars (`factioninfo`, `factionleaderboard`, `warstatus`, `startwar`,
`endwar`, `cancelwar`, `extendwar`, `joinfaction`, `leavefaction`,
`optoutfaction`, `myfaction`, `faction_assign`, `factionscore`,
`war_history`), adventure actions (`adventure`/`adv`, `adventure_status`,
`adventure_cancel`, `adventure_stats`), and voice controls
(`voice`/`voiceops`).

Discord limits a bot's application command tree to 100 commands globally. The
hybrid set stays below that limit; the scheduled-task/news/weather commands
(`add_task`, `remove_task`, `list_tasks`, `edit_task`, `pause_task`,
`resume_task`, `run_task`, `add_topic`, `list_topics`, `remove_topic`,
`clear_topics`, `news`, `update_location`, `get_weather`, `qa_add_task`,
`qa_remove_task`, `qa_list_tasks`), `services`, `dbstatus`, and the
translation commands (`to_english`/`to_marathi`) remain prefix-only.

Other intentionally prefix-only commands: the free-form chat entry points
`!derf`/`#nic`; `deadletters` and `data` admin commands (variadic arguments
plus confirmation/attachment flows); interactive image-generation commands
(`generate`/`spack`/`dnd`/`spork`, `img`, `photo`, `draw`) because of
reaction/button retry flows and DM/guild permission semantics; and `search`
(background queue-based result delivery). These keep their existing prefix
commands and aliases. Further commands can be ported incrementally with
`@commands.hybrid_command`, keeping the total tree under 100.

## Discord data and schedules

Set `GUILD_ID` to the server's numeric ID and `CHAT_CHANNEL_ID` to a channel
in that server. An empty, invalid or zero guild ID disables XP, factions,
emoji tracking, reports and scheduled commands. Use separate SQLite data
files for each server. Existing XP, faction, emoji and preference data belong
to this installation and cannot be separated reliably by their original
source. Daily emoji trends start with the first new event after the upgrade.
Weekly metrics without a known guild stay in SQLite and are excluded from
guild reports. Back up the databases before upgrading.

Per-guild runtime settings live in `server_config.db` (`guild_config`) and
are managed with `!config` (Derf) or `#config` (Nic), Manage Server required.
`GUILD_ID`, `CHAT_CHANNEL_ID`, `VOICE_CHANNEL_ID`, `LEVEL_ROLE_MAPPING_JSON`,
`PRESTIGE_ROLE_ID`, feature defaults, XP cooldown, retention, and image
environment values remain the fallback for the configured guild and legacy
single-server installs. Other guilds have no implicit env fallback: they only
receive explicit per-guild overrides and features stay off until enabled.
`config` shows each effective value with `source: env` or `source: guild`;
`config set <key> <value>`, `config clear <key>`, `config reset [key|all]`,
`config get <key>`, and `config keys` manage keys:
`chat_channel_id`, `voice_channel_id`, `prestige_role_id`,
`level_role.<level>`/`level_roles` (JSON map), `features.leveling|emoji|
faction|metrics|quotes|macros|schedules`, `xp_cooldown_seconds` (0-86400,
default 10), `retention.<bot_usage|weekly_metrics|emoji_daily|
emoji_daily_user|quotes|macros>` (0-3650 days, 0 keeps forever),
`image_allow_guild`/`image_allow_dm`, and `image_quota_per_hour|day`.
Mutations bump a shared revision so both bot processes refresh immediately;
values are validated and logs include actor/guild/key only, never raw
values. `server_config.db` is included in `just backup` and left untouched by
data-admin XP resets.

Quotes stay in the guild and channel where someone added them. DMs do not
participate. Old quotes without a recorded audience stay in the database
and remain hidden. Only a moderator with Manage Messages can remove a macro
that predates numeric creator IDs.

News and QA schedules post to `CHAT_CHANNEL_ID`. Each user can schedule five
jobs of each kind with a minimum interval of five minutes. Task lists show
your own jobs, or all jobs at that destination if you have Manage Server.
On restart a job waits a full interval. Failed or partial deliveries leave
the last successful delivery time intact and wait for the next regular run.

The first upgraded launch adds destination columns to `news_agent.db` and
`insult.db`. Schedules with missing or mismatched destination IDs stay paused.
You can recreate them with `!add_task` or `#qa_add_task`. To restore a known
legacy job, stop the bots after the upgrade and review its ID, owner, name
and intended destination in the relevant database. For example, if job 7
is verified for server 123 and channel 456, run this in that database,
substituting the verified IDs, then restart the bots.

```sql
UPDATE scheduled_tasks SET guild_id = 123, channel_id = 456, status = 'pending'
WHERE id = 7 AND guild_id IS NULL AND channel_id IS NULL;
```

## Diagnostic tools

Set `OWNER_DISCORD_ID` to the Discord user ID allowed to request host status
and container logs through `!services`, `!derf` and `#nic`. **Leaving it empty
disables Discord diagnostics.** Time and weather remain
available through ordinary chat. An authorized reply is visible to everyone
who can read the channel.

Network diagnostics use only operator-configured `SSH_HOSTS`, `SERVICE_URLS`
and `SSL_HOSTS`. HTTP health probes check the configured URL directly.

Text replies can play in voice from `CHAT_CHANNEL_ID` when everyone in the
configured voice room can read that channel. The channel breakdown report is
delivered by DM and includes guild channels visible to its requester.

The [pet API](../api/README.md) grants diagnostics to authenticated requests.
Update the bot worker before or alongside the API. Older workers ignore tool
permissions. The new worker limits queued requests without an explicit grant
to time and weather. Keep write access to Redis restricted to trusted producers.

## Chat history

The bots talk directly to LM Studio's local server with no workspace API or
token. Text conversations keep bounded context in a local SQLite database
(`chat_history.db`). Conversation memory is opt-in and **off by default** for
text, voice, and pet requests. Existing AnythingLLM history databases are left
untouched.

Use `!memory` (or `#memory` on Nic) to inspect status and limits. Change
settings with Manage Messages permission where noted:

- Text: `!memory on` scopes sessions to each author in the server and channel;
  `!memory on channel` (or `!memory mode channel`) shares one session per
  server and channel; `!memory off` (or `!memory mode none`) turns it off.
  `!memory clear` clears the current user session, or a channel session with
  Manage Messages permission. `!reset` and `!newchat` clear the current text
  conversation. When enabled, text turns replay that scope's stored history.
- Voice: `!memory room on` (or `room room`) shares one session per voice room;
  `!memory room user` keeps sessions per speaker in the room; `!memory room off`
  disables voice memory; `!memory room clear` clears the caller's user session,
  or the shared room session with Manage Messages permission.
- Pet: `!memory pet on` enables pet API `session_id` memory for the single pet
  connection (shared by both bots' commands); `!memory pet off` disables it;
  `!memory pet clear` deletes stored pet turns (both `godot` and `android`).
  API clients must send a valid `session_id` (`^[A-Za-z0-9_-]{1,128}$`). The
  desktop pet persists its ID in `user://dorf_memory.cfg` (`DORF_MEMORY_FILE`
  overrides); `!memory pet clear` clears stored pet history server-side. The
  pet also keeps per-server connection settings/tokens in
  `user://dorf_settings.cfg`, recent transcript entries in
  `user://dorf_history.cfg`, recoverable accepted requests in
  `user://dorf_request.cfg` and window positions/taskbar preference in
  `user://dorf_window.cfg` (`DORF_SETTINGS_FILE`, `DORF_HISTORY_FILE`,
  `DORF_REQUEST_FILE`, `DORF_WINDOW_FILE` and `DORF_SUMMON_FILE` override
  those paths). Opt-in hidden-reply desktop notifications persist in
  `dorf_settings.cfg`; the About dialog uses `DORF_UPDATE_URL` for manual
  update checks. Clear transcript history from the pet's History window; it is
  local to each server URL.

Mode changes, shared channel/room clears, and pet controls require Manage
Messages in a server (room/pet controls must come from the configured server,
not DMs or another guild, and require `GUILD_ID`/`VOICE_CHANNEL_ID`). Text mode
changes can also be used in a DM channel.
In user scope, `!memory clear`, `!reset`, and `!newchat` work without Manage
Messages; in channel/room scope those require it. Clearing removes the active
scope; managers clearing while mode is off remove both user and shared scopes.
Both bots use their own prefixes (`!` for Derf, `#` for Nic); pet mode is
shared.
When memory is off, turns remain stateless and no stored history is attached.
Idle-expired rows are ignored and replaced on the next stored exchange; older
rows are removed by the matching scope's clear command or the retention sweep.

Tune history with `CHAT_HISTORY_MAX_MESSAGES` (default `40`),
`CHAT_HISTORY_MAX_AGE_DAYS` (`14`), `CHAT_HISTORY_MAX_CHARS` (`8000`),
`CHAT_HISTORY_RETENTION_DAYS` (`90`) and `CHAT_HISTORY_SESSION_TTL_HOURS`
(`24`, idle session expiry; `0` disables). The hourly worker sweep removes rows
older than the retention window. `CHAT_HISTORY_DB` overrides the database
path (keep it under `client/` so `just backup` includes it).
`LLM_TIMEOUT_S` (`120`) and `LLM_MAX_CONCURRENCY` (`2`) tune LM Studio calls.
`LLM_MAX_CONCURRENCY` still caps concurrent model work across all independent
Discord/Android/desktop/quick response consumers and voice workers.

## Source reply queues

The bot process runs one single consumer task per reply queue:
`response_queue` (Discord text and legacy pet jobs draining from older APIs),
`response_android_queue`, `response_desktop_queue`, `pet_check_queue` (built-in
quick checks that bypass generation), and `pet_tts_queue`. The queue mapping is
declared in `shared/contract.json` (`queue_sources`) with per-queue bounds in
`queue_limits`; each consumer publishes `worker_ready:<queue>` and records the
queue/source in request stages, results, SSE events, and history. Android and
desktop generation are independent of Discord text, and quick checks never wait
behind model calls. The worker chooses `pet_result` vs `pet_response` from the
job's `source`, so pet jobs already sitting on `response_queue` during an
upgrade continue to be served. Do not run a second bot process to scale
consumers: every queue assumes a single consumer. See
[architecture](../docs/architecture.md#sourcepriority-semantics) and
[upgrade](../docs/upgrade.md) for rollout/drain boundaries.

## Local services

`docker-compose.yml` defines Redis on `127.0.0.1:6379` and the ROCm
Whisper server on `127.0.0.1:9191`. Whisper uses host networking and an
explicit server port. Its model is stored in `models/ggml-base.en.bin`.

Run `just model` once to download the model, then `just up` to start the
containers, headless LM Studio server and model, STT worker, bot, and API.
`just up` and `just restart` use the `lms` CLI to start the LM Studio server
on `127.0.0.1:1234` when it is not already running and load `LMSTUDIO_MODEL`
(`qwen/qwen3-4b-2507` by default) with `LMSTUDIO_CONTEXT_LENGTH=8192`
when no model is loaded. Set `LMSTUDIO_CLI` if `lms` is not on `PATH` or at
`~/.lmstudio/bin/lms`. Quit the LM Studio desktop UI when using headless mode
so it does not compete for port 1234. `just whisper-up` starts or updates this
checkout's Whisper container. `just whisper-down` stops it and `just check`
checks the stack. If an older standalone `derf-whisper` container conflicts,
resolve that container from its original deployment before using Compose.
`just redis-up` and `just redis-down` manage Redis alone.

The background launcher tracks the processes it starts in `.stack/`. If a
foreground, systemd, or legacy process from this checkout is running, stop it
from its original session before switching to the launcher. `just restart`
stops and starts the full stack (Compose containers included); use
`just restart --apps-only` to restart only the bot, worker, and API while
Redis and Whisper keep running. `just stop` also stops the Compose containers
from this checkout and keeps the Redis volume; `just stop --apps-only` stops
only the app processes. The LM Studio server is left running by `just stop`;
start or verify it with `just up model`, `just restart`, or `just status
model`. `just up`, `just stop`, `just restart`, `just status`, and `just logs`
all accept component selectors (`all`, `apps`, `bot`, `worker`, `api`, `model`,
`redis`, `whisper`, `containers`).

Use `just logs` for routine bot, worker, and container output. It detects
whether the checkout runs under the launcher or systemd user units and selects
`tail` files, `journalctl --user`, or `docker compose logs` accordingly, with
`--lines N` and `--since "30 min ago"` options:
`just logs bot --lines 200 --since "30 min ago"`. The background bot writes
its normal logs to the rotating `bot.log`; the launcher capture file
`bot.nohup.log` is included for startup errors. `just up-logs`, `bot-logs`,
`worker-logs`, and `docker-logs` remain thin aliases for `just logs` selectors.

The launcher starts a small log reader for each app and container log
follower. It rotates each `*.nohup.log` and the Redis and Whisper mirrors
in `logs/` at 50 MiB, keeping one backup at `.stack/<process>.previous.log`.
An oversized file from an earlier version moves to the backup on the next
start. Starting an already running process leaves its output alone.

The bot sends audio through Redis to `whisper_worker.py`, which defaults to
`http://127.0.0.1:9191/inference`. `WHISPER_URL` can override that endpoint.
Restart an existing STT worker after changing the URL; the Discord bot
itself does not need a restart for this port change.

From the repository root, `just ready 30` waits up to 30 seconds for the API
to report a working Redis connection and for the configured Whisper HTTP
endpoint to respond. `just status` also verifies the local API, bot and worker
processes belong to this checkout.

For the optional systemd workflow, run `just install-services` from `client/`.
It renders three hardened user units with this checkout's paths and the Poetry
executable on your PATH; paths with spaces or `%` are quoted/escaped safely.
It leaves the services disabled on first install. The units set
`UMask=0077`, `ProtectSystem=strict` with write access limited to the checkout
runtime data and Poetry/Python caches, `PrivateTmp=true`,
`NoNewPrivileges=true`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`,
and `TimeoutStopSec=35`, and load the matching `.env` file when present
(`EnvironmentFile=-...`; the applications still load dotenv themselves).
Follow logs with `just logs` (or `journalctl --user -u <unit> -f` /
`docker compose logs` for Redis and Whisper). Add optional limits such as
`MemoryMax=2G` with `systemctl --user edit <unit>` instead of editing the
rendered files. Do not mix systemd user units with `just up`; stop one
workflow first. Re-run `just install-services` after moving the checkout or
changing the Poetry executable.

For UI work without the real stack, `just mock-api` (or
`cd api && poetry run uvicorn mock_app:app --host 127.0.0.1 --port 8100 --reload`)
serves the pet contract from pure memory with deterministic replies, stage
progression, cancellation, quick-check cards/links, speech WAVs, and SSE
events. No Discord credentials, Redis, Docker, or LM Studio are needed.

## Kokoro TTS on Arch and ROCm

Install the system ROCm PyTorch build and ROCm headers for your GPU. From
`client/`, run `just install`, then `just tts-deps`. The installer checks that
the Poetry environment can import system PyTorch, installs the pinned Kokoro
dependencies, and runs a synthesis test on the GPU.

`just tts-deps` and `client/poetry.toml`'s `system-site-packages = true` are
fragile by design: Poetry cannot lock or own the manually installed Kokoro/ROCm
stack (misaki declares Python < 3.13), so recreating the Poetry environment
requires re-running `just tts-deps`; `just doctor` reports a warning when the
optional Kokoro import is missing. See
[environment.md](../docs/environment.md#tts-and-dependency-notes).

TTS workers warm the active provider on startup and publish readiness to
Redis. `tts_ready:<provider>` is a JSON heartbeat with a 15-second TTL,
refreshed every 5 seconds while the worker runs and removed on graceful
shutdown; `tts_error:<provider>` keeps the last bounded warm-up or synthesis
failure for 300 seconds (JSON with provider, voice, error type, message and
time). Pet synthesis failures also write `pet_tts_error:<unique_id>` for 600
seconds without changing the `pet_tts:<id>` result key. Set
`TTS_FALLBACK_PROVIDER` to one or more comma-separated provider names to try
after `TTS_PROVIDER` fails; each fallback is imported only when needed.

## Image generation jobs and permissions

Image generation keeps its single in-memory consumer per bot process while
Redis stores bounded job metadata, queue order, ETA estimates, per-user quota
counters, cancellation flags, and recent-output history. Each accepted job gets
an ID such as `img-3`; the acknowledgement reports its queue position and a
bounded ETA (based on recent successful job durations, clamped by
`IMAGE_ETA_MIN_S`/`IMAGE_ETA_MAX_S`, default 45s per job when no history
exists).

Commands:

- `!img <prompt> [--seed N] [--size WxH] [--negative "text"]` generates an image
  with validated options (`--size` 64–1536 in multiples of 8, seed
  0..2^63-1, negative prompt up to 500 characters). Prompts are capped at
  1,000 characters.
- `!img status [job_id]`, `!img history`, and `!img cancel <job_id>` inspect or
  cancel a job from the same user (moderators may cancel/inspect any job).
  Queued cancellation removes the job immediately; in-progress jobs observe a
  cancel flag before generation and before delivery.
- Existing `!draw`, `!photo`, `!spork`, `!spack`, `!generate`, `!dnd`, emoji,
  and reaction flows keep working. Generated replies carry a Retry button
  restricted to the requester; the existing `🔄` reaction also retries `!img`.
- Recent-output history is per user and bounded (`IMAGE_HISTORY_MAX`, default
  20 entries; `IMAGE_HISTORY_TTL_S`, default 86400 seconds). Job metadata
  expires after `IMAGE_JOB_TTL_S` (default 3600). Discord image jobs keep using
  Discord attachments as their delivery path.
- The public `generate_image` tool used by pet/API requests also registers each
  generated image in shared API media storage: bytes are copied atomically to
  `API_MEDIA_DIR` (default `client/output/api-media`, `0600`, symlink/path-escape
  protection) and bounded metadata is written to `api_media:<id>` with
  `MEDIA_OUTPUT_TTL_S` (default 3600). The worker collects structured descriptors
  through a request-scoped context collector (like `collect_tool_links`) and
  adds a `media` array to mobile results: `{"id","url":"/api/media/<id>","kind":"image","mime","bytes","width","height"}`.
  Existing `links` and human-readable response text stay intact; desktop/Discord
  replies remain human-readable. Generated keys are deleted by API request purge
  and expire with their TTL. Limits shared with the API: `MEDIA_MAX_BYTES`
  (5 MiB), `MEDIA_MAX_DIMENSION` (8192), `MEDIA_MAX_REQUEST_ATTACHMENTS` (4),
  `MEDIA_ATTACHMENT_TTL_S`, `MEDIA_ATTACHMENT_MAX_PER_CALLER`,
  `MEDIA_OUTPUT_TTL_S`. Prompt text, image bytes, and filesystem paths are never
  logged or stored in Redis metadata. Model/prompt support for image inputs is
  metadata-only (`vision` is false); the worker includes bounded attachment
  kind/name/dimension markers in the prompt and tool context, not pixels or
  absolute paths.

Permissions are env-configurable and safe by default: direct messages are
allowed (`IMAGE_ALLOW_DM=true`) and guild use is disabled (`IMAGE_ALLOW_GUILD=false`,
preserving the existing DM-only behavior of `!photo`, `!draw`, `!spork`, and
the new `!img`). Set `IMAGE_ALLOW_GUILD=true` to enable them in servers, or
`IMAGE_ALLOW_DM=false` to disable DMs. Legacy `!spack`, `!dnd`, and reaction
image flows keep their existing behavior.

Per-user quota defaults to **10 jobs per hour and 20 jobs per day** and is
stored in persistent Redis fixed-window counters, so limits survive bot
restarts. Override with `IMAGE_QUOTA_PER_HOUR` / `IMAGE_QUOTA_PER_DAY` (`0`
disables a window). The global queue limit is `IMAGE_QUEUE_MAX` (default 20).
Quota is charged at admission, including jobs later cancelled.

## Operational metrics and report filters

`metrics.db` records voice, pet, image, and LLM outcomes and durations in the
migrated `metric_events` table (kind, operation, outcome, duration, user/
guild/channel IDs, source, and a safe error type). Prompts, answers,
attachment bytes, and raw error messages are never stored or logged there.
`!metrics [type=voice|pet|image|llm] [from=YYYY-MM-DD] [to=YYYY-MM-DD] [days=N]`
shows success/failure counts and average/max durations for the configured
server (all time unless a date filter is supplied). Existing `!activity_over_time`,
`!top_users`, `!channel_breakdown`, `!command_usage`, `!command_trends`, and
`!weekly_summary` accept the same `type=`, `from=`, `to=`, and `days=` filters
(plus `--type`, `--from`, `--to`, `--days` aliases). Date days are interpreted
in the requester's saved timezone (UTC when unset), converted to UTC query
bounds, and capped at 366 days; queries are guild-scoped and row-bounded.

## Optional ComfyUI assets

See the [environment reference](../docs/environment.md) for every client and
API variable/default, and [voice-pipeline](../docs/voice-pipeline.md) for the
current voice/STT/TTS flow. The [upgrade runbook](../docs/upgrade.md) covers
backups, ordered migrations, queue format changes, and rollback boundaries.

Set `COMFYUI_HOST` to the ComfyUI host and port. Attachment workflows also
need a writable `COMFY_INPUT_DIR` that points to the server's input folder.
The default input folder is `~/ComfyUI/input`.

| Feature | Files relative to `client/` |
|---|---|
| `!spack` and `!generate` | `war_waifus.json`, `checkpoints.json`, `waifu_prompts.json` |
| `!spork` and `!img` | `war_waifus.json`, `checkpoints.json` |
| `!dnd <character>` | `war_waifus.json`, `checkpoints.json`, `dndchars/<character>.json` |
| `!photo`, `!draw`, image reactions | `input_spack.json` and the shared input folder. Random-prompt reactions also use `waifu_prompts.json`. |

Use workflow JSON exported in ComfyUI API format. The workflows must use the
node IDs expected by `bot/sdcog.py`. A request with missing assets reports what
to install. Sanitized starting examples live in `client/examples/comfyui/`;
copy them into `client/` as `war_waifus.json`, `input_spack.json`,
`checkpoints.json` and `waifu_prompts.json`. `!spack` can also serve a local
image from `spack/`.

## Upgrading the speech workers

For the full backup, migration, upgrade-order, and rollback procedure, see the
[upgrade runbook](../docs/upgrade.md).

Deploy the Discord bot and `whisper_worker.py` together so they use the same
room and request timestamps. They read the same `GUILD_ID` and `VOICE_CHANNEL_ID`.
The new bot can drain existing pipe-delimited TTS and playback entries. Those
entries lack request timestamps and count as older than a matching stop.

If rolling back, let the upgraded bot drain `audio_queue`, `audio_nic_queue`,
`playback_queue`, and `playback_nic_queue` with Discord input paused. The old
bot expects pipe-delimited entries in those queues.

For source-queue rollback, roll back the API before the bot so old API
submissions return to `response_queue`; let the upgraded worker drain
`response_android_queue` and `response_desktop_queue` (and their `:inflight`
lists) before switching to an older bot. Older pet jobs on `response_queue`
are still served by the upgraded worker and require no cleanup.

Whisper keeps a prepared transcript and route in Redis until it publishes the
response or stop command. Retries reuse that result. Redis keeps a dispatch
marker for 24 hours, and SQLite keeps one transcript per trace ID. A recovered
voice request can still produce a chat response. Its Discord audio expires
after `VOICE_SPEECH_MAX_AGE_S` seconds from capture (default `300`).

Follow-ups use capture time, so delayed retries cannot extend a conversation
or replace a more recent speaker. The follow-up window defaults to 60 seconds
(`VOICE_SESSION_TTL_S`). Playback waits up to 15 seconds for a disconnected bot
to rejoin an occupied room, subject to the speech expiry. If two consecutive
stop checks fail, the bot skips that audio. Chat replies remain available.
The Whisper dead-letter queue keeps its latest 200 failed jobs. Hourly audio
cleanup skips queued and in-flight recordings.

## Admin and utility commands

Both bots load `bot.misc` (`!` for Derf, `#` for Nic). `health` (alias
`status`) requires Manage Messages and shows Redis, the pet API
(`DORF_API_URL`, default `http://127.0.0.1:8100`), Whisper
(`WHISPER_URL`, default `http://127.0.0.1:9191/inference`), worker readiness for every source/check queue
(`worker_ready:response_queue`, `worker_ready:response_android_queue`,
`worker_ready:response_desktop_queue`, `worker_ready:pet_check_queue`, plus
`response_nic_queue`), TTS ready/error markers, queue depths, dead-letter
counts, Discord latency and voice status. `deadletters` (Manage Messages) pages five entries at a time for
`whisper`, `response`, `speech` or `all`; aliases such as `stt` and `tts`
work too. `deadletters requeue <queue> <index|all>` and
`deadletters purge <queue> <index|all>` ask for confirmation, restricted to
the caller. Requeue sends Whisper jobs back to `whisper_queue`. Response dead
letters return wrapper jobs to their recorded source queue (including
`response_queue`, `response_android_queue`, `response_desktop_queue`, or
`pet_check_queue`), full voice jobs to the bot persona's voice response queue,
and generic jobs to `response_queue` (Derf) or `response_nic_queue` (Nic). Speech dead letters go to the recorded
audio/playback/control queue when its persona matches, otherwise to the
persona's queue; unknown personas are refused rather than misrouted.

Public utilities are `ping`, `about`/`version` (version from `BOT_VERSION`,
`DORF_VERSION` or `VERSION`, default `0.1.0`), `uptime` (monotonic clock),
`check_bots` (configured voice room and bot voice states, no need to join
voice), and `summarize`/`summary`/`tldr` (text, replied message, or
`http(s)` URL extracted with trafilatura; input capped at 20,000 characters).

Other admin commands (Manage Messages): `errors` shows a bounded digest of
recent ERROR/CRITICAL log event names without prompt or payload text, and
`dbstatus` reports the SQLite migration ledger, pending migrations and the
latest pre-migration backup for every bot database. At startup the bot applies
ordered schema migrations before connecting; existing non-empty databases are
backed up under `client/backups/pre-migration/`
(`DORF_MIGRATION_BACKUP_DIR` overrides) before a pending migration runs.
Set `LOG_FORMAT=json` for one JSON log object per line; both text and JSON logs
include `request_id=`/`request_id` from API headers or worker job IDs.

## Personas, prompts, and voices

Per-persona runtime settings live in `bot/personas.toml` (prompt file, TTS
voice, LM Studio model key, timeout, max spoken length, session mode, optional
workspace/label and generation temperature/max_tokens). Defaults preserve the
existing Derf/Nic behavior. Layer an extra TOML file with
`DORF_PERSONA_CONFIG=/path/to/file.toml`, or override fields with env vars like
`DORF_PERSONA_DERF_MODEL` or `DORF_PERSONA_NIC_VOICE`. `TTS_VOICE` and
`TTS_VOICE_NICOLE` remain as fallback voices.

System prompts under `bot/prompts/` are loaded through the versioned prompt
loader (SHA-256 versions are shown in admin output); translation, insult, and
context-summary prompts now live in tracked files too. Both bots expose a
`persona`/`personas` admin command (Manage Messages or `OWNER_DISCORD_ID`):
`persona show [name]`, `persona reload`, and in-memory
`persona set <name> <field> <value>`. `health`/`status` includes the active
persona, prompt version, voice, model, timeout, spoken limit, and session mode.
Audio workers read the configured voice when they start; restart a worker
after changing a voice.

## Preferences and tool context

Shared per-user preferences live in `preferences.db` under `client/`
(`PREFERENCES_DB` overrides). Commands on both bots: `timezone [Area/City|auto]`,
`units [metric|imperial]`, and `prefs`/`preferences`. `update_location` keeps
writing the legacy news location while also syncing the shared store; weather
lookups fall back to the legacy location for older rows.

Tool calls receive a read-only `ToolContext` with the requesting user/guild/
channel, timezone, units, and location. Time questions use the user's timezone,
weather uses their saved location and units, and a new
`get_weather_forecast(location, days, units)` public tool provides a 1–3 day
forecast. Contextvars are propagated into the LM Studio tool worker pool.

## Macros and on-demand burns

Macros support description, comma-separated aliases, and usage metadata:
`addmacro`, `showmacro <name>`, `editmacro <name> <response|description|alias|usage> <value>`
(creator or Manage Messages; `-` clears optional fields), and `listmacros`.
Names are validated and capped (50 chars), responses cap at 2,000 chars, and
aliases trigger only when unambiguous and never override real commands.
Nic exposes `#insult [target]` / `#burn [target]` with a per-user cooldown and
mention-escaped target text.

## Reminders and scheduled tasks

Both bots load `bot.reminder_cog`, storing reminders in `reminders.db` under
`client/` (`REMINDERS_DB` overrides). Commands use the bot's own prefix:
`remind <when> <message>` for relative durations (`10m`, `1h30m`, `in 2h`) or
daily times (`remind daily 09:30 Standup`, `remind 09:30 daily Standup`),
`reminders`/`remindlist` to list active reminders with the next run in the
user's timezone, and `unremind <id>`/`remindcancel <id>` to cancel (owner or
moderators). Daily times use the user's saved `timezone`. Each user can keep
20 active reminders; messages cap at 500 characters. Reminders survive
restarts, deliver to the source channel with DM fallback, retry failed one-off
deliveries up to three times with backoff, and advance daily occurrences to
the next local time. Both bots claim due reminders atomically so only one
delivers. Delivery attempts also publish bounded JSON events to the Redis list
`reminder_events` (latest 1,000) for future API consumers. The model can call
the public tools `create_reminder`, `list_reminders`, and `cancel_reminder`
from Discord requests (they require a Discord user/guild/channel context; pet
and phone requests without identity are refused).

News/QA schedules share management commands in `scheduled_base`:
`edit_task <id> interval <minutes>`, `edit_task <id> target <#channel|channel-id|here|none>`,
`pause_task <id>`, `resume_task <id>`, and `run_task <id>` (owner or Manage
Server). Listings show resolved usernames, active/paused status, next and last
run, delivery status, and optional target channels; legacy/foreign tasks stay
inert. News topics deduplicate case-insensitively (topic + source), cap at 10
per user, and support `remove_topic <topic|number> [source]` and
`clear_topics [confirm]`.

## Notes, lists, polls, and moderation

Both bots load `bot.notes_cog`, storing personal notes/checklists in `notes.db`
(`NOTES_DB` overrides). Commands: `notes`/`note` (`add`, `list [page]`,
`show <id>`, `search <query>`, `delete <id>`) and `lists` (`create`, `list`,
`show <name> [page]`, `add`, `done`, `undo`, `remove`, `delete`). Notes and
lists are scoped by user and guild/DM, bounded/paginated, and delete actions
require confirmation by the requester. Model tools expose the same CRUD via
`bot/tools/notes.py`, backed by validated adapter metadata in
`bot/tools/adapters.py` for future calendar/music/home adapters.

`poll`/`p` supports legacy Yes/No usage (`poll <question>`) and quoted
multi-option polls (`poll "<question>" "<option 1>" "<option 2>" [duration]`)
with 2–10 options, 30s–24h durations, editable votes, live counts/percentages,
and creator/Manage Server early close; closed polls disable voting and show
final results. Deleting a macro now uses the shared confirmation view.

Derf loads `bot.moderation`, storing warnings in `moderation.db`
(`MODERATION_DB` overrides). Commands: `warn`, `warnings`/`warns`,
`delwarn`/`unwarn`, `clearwarnings`/`clearwarns`, `timeout`, `kick`,
`purge`, and confirmed `ban`. Commands enforce guild scope, Discord
permissions, role hierarchy/self/bot/owner guards, bounded reason/count/
duration inputs, DM target where possible, and post mention-safe audit embeds.
Leaderboards and info commands for leveling, emoji, factions, quotes, and
macros now share Prev/Next pagination from `bot/ui.py`, show total pages, and
calculate shares against full totals; only visible pages resolve members.

## Unified tools, TTS providers, and voice controls

Every model tool has validated policy metadata (description, public/diagnostic
access, timeout, cache, permissions, identity requirement, category) in
`bot/tools/adapters.py` and `bot/tools/registry.py`. Public unified tools now
include web search, knowledge/RAG search, translation, image generation,
weather/forecast, datetime, reminders, and notes/checklists. `MODEL_TOOL_SELECTION`
keeps the regex routing fast path and lets eligible clients try optional model
tool selection with a budgeted fallback to normal chat; set it to `0` to
disable the optional path. Tool source links are recorded through the request
context, and mobile `pet_result` includes a bounded optional `links` list when
URLs are present. Image tool output paths are local; serving them to pet/phone
clients still needs an API route.

`TTS_PROVIDER=piper` enables the lightweight CPU Piper provider
(`PIPER_BIN`, `PIPER_MODEL`, `PIPER_VOICES`, `PIPER_VOICE`, `PIPER_LANG`,
`PIPER_TIMEOUT_S`), while Kokoro exposes its contract-backed voice catalog and
speed/language capabilities. Providers report capabilities/voices and validate
configured voice IDs during startup warm-up; `!voices [provider]` shows the
catalog and `/api/tts/voices` exposes it over the API. Piper voices can be
specified as `id` or `id=/path/model.onnx`.

Both bots load `bot.voice_admin_cog`, backed by `voice_ops.db` (`VOICE_OPS_DB`
overrides) with runtime settings, per-user controls, and metrics. Admin
commands (Manage Messages or `OWNER_DISCORD_ID`): `voice status`, `voice join`,
`voice leave`, `voice skip`, `voice pause`, `voice resume`,
`voice mute [on|off|toggle]`, `voice relay [on|off|toggle]`,
`voice config [show|get|set|reset]`, `voice metrics`, and paginated
`voice transcripts [page]` (admins see all; users see their own). Users can
run `voice optout [on|off|toggle]` and `voice unmute`. Settings fall back to
`VOICE_RELAY_ENABLED`, `VOICE_MUTED`, `VOICE_SESSION_TTL_S`,
`VOICE_SPEECH_MAX_AGE_S`, and optional `VOICE_WAKE_ALIASES_DERF`/`_NIC`;
read-only model/language/provider status comes from persona/TTS configuration.
Opted-out users' audio is discarded before transcription/relay, paused
playback gates new speech, and counters cover transcription, responses,
playback, stops, and failures without logging content.

## Request lifecycle, voice chunks, factions, adventures, and emoji depth

The API now supports server-side cancellation: `POST /api/requests/{id}/cancel`
and `POST /api/pet/requests/{id}/cancel` (plus `DELETE /api/requests/{id}`),
removing queued jobs and setting a cancellation marker the worker checks before
model/TTS work and before publishing. Desktop and mobile requests share rich
`request_stage:{id}` state (timestamps, elapsed time, queue position/depth,
TTS states, cancellation), exposed via authenticated `GET /api/requests/{id}`
while `GET /api/pet/requests/{id}` and plain `pet_stage:{id}` remain
compatible. `/api/version`, `/api/v1/version`, `/api/capabilities`, and
`/api/v1/capabilities` expose API/contract versions and feature limits.

Voice answers are split into ordered sentence/chunk TTS jobs, synthesis of the
next chunk overlaps playback of the current one, retries keep earlier chunks
ahead of later ones, and playback enforces ascending line order with bounded
gap handling (`PLAYBACK_ORDER_GAP_TIMEOUT_S`). Interaction/stop/expiry checks
cancel remaining chunks; old playback payloads decode as line 1.

Faction controls add `extendwar`, `endwar`/`stopwar`, `cancelwar`, paginated
per-war `war_history`, `joinfaction`/`choosefaction`, `leavefaction`,
`optoutfaction`, `myfaction`, admin `faction_assign`, `factionscore`, and
leveling `adminxp` plus `levelrole set/clear/list/reset`
(`LEVEL_ROLE_MAPPING_JSON` optionally seeds role mappings). War history stores
per-war snapshots and remains duplicate-safe across rollover/restart.

Adventures persist in `adventure.db` (`ADVENTURE_DB`); `adventure` resumes
after restart and accepts scenario/difficulty options, while `adventure status`,
`adventure cancel`, `adventure stats [member]`, and `adventure help` manage
quests. Choices are invoker-only buttons with reaction fallback; scenarios and
difficulties alter odds/rewards, and completed/waiting quests record bounded
history and award XP once.

Emoji stats include server-wide `emojitop`/`et`, per-user daily `emojidaily`/`ed`,
and date-range `emojirange`/`er` (plus existing `emojistats`/`emojileaderboard`),
all with pagination and exact share denominators. Per-user daily history starts
with new events after emoji migration v3; legacy lifetime totals remain
available.

## Admission quotas, history, barge-in, data admin, and retention

API admission now emits stable `code` values (`queue_full`, `worker_offline`,
`queue_unavailable`, `rate_limited`) with adaptive/rate-limit `Retry-After`
and queue/rate headers. `DORF_CLIENT_TOKENS` adds named client labels for
per-client quotas, stage metadata, and history; legacy `DORF_API_TOKEN`,
Tailscale, and local modes keep their labels and behavior. `GET /api/requests?limit=`
lists recent metadata-only requests, `/purge` clears result/stage/TTS keys and
pet WAVs, and `DELETE /api/requests/{id}` cancels pending work or purges
terminal work. TTLs are configured by `RESPONSE_TTL_S`, `REQUEST_STAGE_TTL_S`,
`REQUEST_CANCEL_TTL_S`, `PET_TTS_TTL_S`, `REQUEST_HISTORY_TTL_S`, and
`REQUEST_HISTORY_MAX`; rate/queue settings use `CLIENT_RATE_LIMIT_PER_MINUTE`,
`CLIENT_RATE_WINDOW_S`, `CLIENT_QUEUE_LIMIT`, and `ADMISSION_RETRY_AFTER_MIN_S`/
`_MAX_S` (env overrides contract defaults).

Voice barge-in is controlled by `VOICE_BARGE_IN_MODE` or `voice config set barge_in_mode`
with `stop_phrase_only` (echo-safe default) and `barge_in` (stop playback and
process speech as the next turn). Barge-in stop controls use the existing
control queue/cutoff, preserve the new response, log metadata-only events, and
record barge-in metrics.

Data admin tooling: `python3 scripts/data_admin.py export|import|reset|status`
supports JSON round-trips, guild filters, dry-runs, confirmation, SQLite
backups under `client/backups/pre-data-admin/`, and transactional rollback.
Both bots load `bot.data_admin_cog` (`data status|export|import|reset`, Manage
Server/owner) with invoker-only confirmations and configured-guild defaults.
`server_config.db` (both bots' `bot.server_config_cog`) adds per-guild
`config` (`!config`/`#config`, Manage Server) plus admin
`ignore_channel`/`ignore_category`/`unignore`/`ignored`, `retention
show|set|reset`, and confirmed `sweep` (preview/dry-run; backups under
`DORF_SWEEP_BACKUP_DIR`), and user `privacy`/`tracking` opt-outs. Per-guild
config overrides channel resolution, guild/listener feature toggles, level and
prestige roles, XP cooldowns, retention, and image permissions/quotas where
configured; clearing an override restores env/default fallback. Ignore rules
and user opt-outs suppress XP, emoji, faction, and metrics recording; visibility
opt-outs hide users from leaderboards/top-user reports. Retention defaults:
metrics events 90d, weekly metrics 365d, emoji daily 180d, quotes/macros 0
(forever), configurable 0–3650 days globally (`retention`) or per guild
(`config set retention.<type> <days>`). Legacy rows without timestamps are
preserved, and sweep logs counts only.
