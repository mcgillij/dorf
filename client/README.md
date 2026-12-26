# DORF client

Follow the [checkout setup](../README.md#set-up-a-checkout) and copy
`.env.example` to `.env` in this directory. The bot and Whisper worker read
this file. Exported variables take precedence.

## Discord data and schedules

Set `GUILD_ID` to the server's numeric ID and `CHAT_CHANNEL_ID` to a channel
in that server. An empty, invalid or zero guild ID disables XP, factions,
emoji tracking, reports and scheduled commands. Use separate SQLite data
files for each server. Existing XP, faction, emoji and preference data belong
to this installation and cannot be separated reliably by their original
source. Daily emoji trends start with the first new event after the upgrade.
Weekly metrics without a known guild stay in SQLite and are excluded from
guild reports. Back up the databases before upgrading.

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
  overrides); `!memory pet clear` clears stored pet history server-side.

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

## Local services

`docker-compose.yml` defines Redis on `127.0.0.1:6379` and the ROCm
Whisper server on `127.0.0.1:9191`. Whisper uses host networking and an
explicit server port. Its model is stored in `models/ggml-base.en.bin`.

Run `just model` once to download the model, then `just up` to start the
containers, STT worker, bot, and API. `just whisper-up` starts or updates this
checkout's Whisper container. `just whisper-down` stops it and `just check`
checks the stack. If an older standalone `derf-whisper` container conflicts,
resolve that container from its original deployment before using Compose.
`just redis-up` and `just redis-down` manage Redis alone.

The background launcher tracks the processes it starts in `.stack/`. If a
foreground, systemd, or legacy process from this checkout is running, stop it
from its original session before switching to the launcher. `just restart`
restarts the app processes while Redis and Whisper keep running. `just stop`
also stops the Compose containers from this checkout and keeps the Redis volume.

Use `just up-logs` for routine bot, worker and container output. The background
bot writes its normal logs to the rotating `bot.log`. `just bot-logs` shows
the separate stdout and stderr capture, including startup errors.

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
It renders the three user units with this checkout's paths and the Poetry
executable on your PATH. It leaves the services disabled on first install.
Run it again after moving the checkout or changing the Poetry executable.

## Kokoro TTS on Arch and ROCm

Install the system ROCm PyTorch build and ROCm headers for your GPU. From
`client/`, run `just install`, then `just tts-deps`. The installer checks that
the Poetry environment can import system PyTorch, installs the pinned Kokoro
dependencies, and runs a synthesis test on the GPU.

## Optional ComfyUI assets

Set `COMFYUI_HOST` to the ComfyUI host and port. Attachment workflows also
need a writable `COMFY_INPUT_DIR` that points to the server's input folder.
The default input folder is `~/ComfyUI/input`.

| Feature | Files relative to `client/` |
|---|---|
| `!spack` and `!generate` | `war_waifus.json`, `checkpoints.json`, `waifu_prompts.json` |
| `!spork` | `war_waifus.json`, `checkpoints.json` |
| `!dnd <character>` | `war_waifus.json`, `checkpoints.json`, `dndchars/<character>.json` |
| `!photo`, `!draw`, image reactions | `input_spack.json` and the shared input folder. Random-prompt reactions also use `waifu_prompts.json`. |

Use workflow JSON exported in ComfyUI API format. The workflows must use the
node IDs expected by `bot/sdcog.py`. A request with missing assets reports what
to install. Sanitized starting examples live in `client/examples/comfyui/`;
copy them into `client/` as `war_waifus.json`, `input_spack.json`,
`checkpoints.json` and `waifu_prompts.json`. `!spack` can also serve a local
image from `spack/`.

## Upgrading the speech workers

Deploy the Discord bot and `whisper_worker.py` together so they use the same
room and request timestamps. They read the same `GUILD_ID` and `VOICE_CHANNEL_ID`.
The new bot can drain existing pipe-delimited TTS and playback entries. Those
entries lack request timestamps and count as older than a matching stop.

If rolling back, let the upgraded bot drain `audio_queue`, `audio_nic_queue`,
`playback_queue`, and `playback_nic_queue` with Discord input paused. The old
bot expects pipe-delimited entries in those queues.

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
