# Discord setup

DORF runs two Discord applications/bots in the same Python process:
**Derf** (prefix `!`) and **Nic** (prefix `#`). This checklist covers the
Developer Portal, intents, OAuth permissions, channel IDs, and voice setup.
For environment variable defaults see [environment.md](environment.md).

## 1. Discord applications and bot users

1. Create two applications in the [Discord Developer Portal](https://discord.com/developers/applications)
   (one for Derf, one for Nic), add a bot user to each, and copy their bot
   tokens into `client/.env`:
   - `DISCORD_BOT_TOKEN` → Derf bot token
   - `NIC_DISCORD_BOT_TOKEN` → Nic bot token
2. Keep tokens only in the ignored `client/.env` (mode 600) or process
   environment. Never commit tokens or paste them into logs/issues. Rotate a
   token immediately if exposed.
3. Invite both bots to the same server. Use the OAuth2 URL generator with
   scopes `bot` and `applications.commands` for each application: commands are
   hybrid, so the original prefixes (`!` Derf, `#` Nic) keep working and the
   same commands are also registered as `/name` slash commands. The
   `applications.commands` scope is required for slash commands; if a bot was
   invited before it was added, open the OAuth2 URL generator again with both
   scopes and the same permissions and re-authorize the bot (prefix commands
   keep working if it is omitted). Grant at minimum the permissions the cogs
   need:
   - View Channels, Send Messages, Embed Links, Attach Files, Read Message
     History, Add Reactions, Use External Emoji (for reports/quote/help embeds
     and reactions)
   - Connect, Speak, Use Voice Activity (voice join/capture/playback)
   - Manage Messages (quotes/moderation/voice settings/help admin gating)
   - Manage Roles (level/faction role sync) and Moderate Members/Kick/Ban
     (moderation cog; ban/kick/timeout require hierarchy) if using those
     features
   - Manage Channels/Scheduled Events only if you use moderation purges or
     scheduled-event features
4. Keep both bots in the configured guild; guild-scoped features are disabled
   when `GUILD_ID` is empty/invalid/`0` and DMs/other guilds are not treated as
   the configured guild. Set `OWNER_DISCORD_ID` to the user ID allowed to run
   privileged diagnostics (`!services`, container logs, owner-gated commands).
   The owner check is shared by both bots; authorized replies are visible to
   the channel.
4. Command sync runs once in the background after each bot loads its
   extensions, so a reconnect does not duplicate registrations and startup is
   not blocked. Global slash commands may take a while to appear in Discord;
   for development, set `SLASH_SYNC_GUILD_ID` to the server ID for immediate
   guild-scoped sync. Sync failures log `slash.command_sync_failed` and leave
   prefix commands available; restart the bot to retry.

## 2. Privileged intents

In each application's **Bot → Privileged Gateway Intents**, enable:

- **Message Content Intent** (required: read message text)
- **Server Members Intent** (required: member lookups/level role sync)
- **Presence Intent** (reported/used by presence-aware status; enable for both)

The bot code requests `message_content`, `members`, `presences`, plus guilds,
messages, reactions, voice states, emojis/stickers, scheduled events, polls,
moderation, DMs, and typing (`client/bot/bots.py`). Discord requires the
three privileged intents above to be enabled in the portal as well as in
code; missing intents cause login/intent errors or broken features.

## 3. Server IDs and channels (`client/.env`)

Create or choose:

1. A text channel for voice transcripts/relays and scheduled news/QA posts.
   Copy its numeric ID (Discord Developer Mode → right-click channel → Copy
   Channel ID) into `CHAT_CHANNEL_ID`.
2. A voice channel the bots will join/listen in. Copy its numeric ID into
   `VOICE_CHANNEL_ID`.
3. Copy the server ID into `GUILD_ID`.
4. Verify the ID values are positive integers (for example `123456789012345678`)
   and `GUILD_ID` matches the server. `just validate-env` checks integer
   parsing; `just doctor`/`!check_bots` checks runtime readiness.
5. Optional/persona environment: `CAPTURE_PERSONA=derf|nic` (which persona
   handles captured voice audio), `OWNER_DISCORD_ID` for diagnostics,
   `DORF_PERSONA_CONFIG`/`DORF_PERSONA_*` for persona overrides, and voice
   defaults (`VOICE_RELAY_ENABLED`, `VOICE_MUTED`, `VOICE_SESSION_TTL_S`,
   `VOICE_SPEECH_MAX_AGE_S`, `VOICE_BARGE_IN_MODE`,
   `VOICE_WAKE_ALIASES_DERF`/`_NIC`). Admin `!voice config` can override
   voice defaults in `voice_ops.db`.

Also set Redis/TTS/tools in `client/.env` and matching `REDIS_*` in
`api/.env`; run `just init-env` to generate shared Redis/API secrets,
`just validate-env`, and `just doctor`. Start the stack with `just up`, then
`just check`. In Discord, `!help`/`#help` (or `/help`), `!ping`/`/ping`,
`!health`/`#health` (or `/health`), and `!check_bots` are good smoke checks.
`health`/`status` requires Manage Messages (or owner for owner-gated admin
commands); public commands work without it. Slash commands and prefix aliases
share checks, cooldowns and error handling; see the
[client README](../client/README.md#slash-and-hybrid-commands) for the hybrid
command list and intentionally prefix-only commands.

## 4. Voice checklist

- [ ] Both bot applications have Connect, Speak, Use Voice Activity, and View
      Channel/Send Messages/Read History on the configured channels.
- [ ] `VOICE_CHANNEL_ID` and `CHAT_CHANNEL_ID` belong to `GUILD_ID`; text
      replies can play in voice only when everyone in the voice room can read
      `CHAT_CHANNEL_ID`.
- [ ] Server voice region/permissions allow bots to join; at least one
      non-bot member is present for capture/playback (empty rooms are skipped).
- [ ] Host has FFmpeg, libopus/PortAudio (`portaudio19-dev`), and audio input
      if the host bot itself captures; otherwise Whisper worker consumes
      uploaded voice packets via Redis.
- [ ] Whisper service is reachable (`WHISPER_URL`, default
      `http://127.0.0.1:9191/inference`); `client/just whisper-up` starts the
      Compose Whisper server; model is downloaded with `client/just model`.
- [ ] TTS provider is configured (`TTS_PROVIDER=kokoro` with
      `client/just tts-deps`, or `piper` with `PIPER_BIN`/`PIPER_MODEL`/
      voice specs); optional `TTS_FALLBACK_PROVIDER` chain.
- [ ] Admin checks: `!voice status`, `!check_bots`, `!health` show connected
      voice state, listening/capturing, TTS readiness, and queue health.
- [ ] Try `!voice join` (or normal voice flow), speak a wake name/prompt, and
      verify transcript/response/playback; test `!voice skip`, `!voice
      pause`/`resume`, `!voice mute`/`unmute`, `!voice leave`, and user
      `!voice optout`/`unmute`.
- [ ] If the room is echo-prone, keep `VOICE_BARGE_IN_MODE=stop_phrase_only`
      (default); set `barge_in` only where feedback is controlled. See
      [voice-pipeline.md](voice-pipeline.md).
- [ ] Optional: for private Android access over Tailscale Serve, configure
      `DORF_TAILSCALE_LOGIN` in `api/.env` and the Android URL path; see
      [android-app/README.md](../android-app/README.md).

## 5. Troubleshooting shortcuts

- Login/intent failure: confirm both tokens, privileged intents enabled in
  portal, and no trailing whitespace in `.env`.
- Commands ignored: confirm prefix (`!` Derf, `#` Nic), `CHAT_CHANNEL_ID`/
  `GUILD_ID` configuration, and that only one bot process is running.
- Slash commands missing: confirm each application has the
  `applications.commands` scope, check logs for `slash.command_sync_failed`,
  and allow time for global propagation or use `SLASH_SYNC_GUILD_ID` in a
  development guild. Prefix commands remain available regardless of slash sync.
- Voice joins but silent: check `!voice status`, TTS readiness/errors, Whisper
  worker/queue, channel readability, and audio host/FFmpeg. See
  [runbook.md](runbook.md#symptom-table).
