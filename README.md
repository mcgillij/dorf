# DORF

DORF runs two Discord bots with a shared voice pipeline and a Godot desktop pet.
The bots and Whisper worker live in `client/`. The pet talks to the FastAPI
service in `api/`, and both Python projects use the same Redis database.

Documentation: [architecture](docs/architecture.md) ·
[environment reference](docs/environment.md) ·
[runbook](docs/runbook.md) · [upgrade and rollback](docs/upgrade.md) ·
[Discord setup](docs/discord-setup.md) · [voice pipeline](docs/voice-pipeline.md) ·
[contributing](CONTRIBUTING.md) · [release notes](docs/release.md) ·
[changelog](CHANGELOG.md) · [MIT license](LICENSE).
The running API serves interactive OpenAPI docs at
`http://127.0.0.1:8100/docs` and the schema at `/openapi.json`. Reply work is
split into explicit source queues (Discord text, Android generation, desktop
generation, and quick checks) with independent single-consumer workers, per-queue
bounds/readiness keys, and legacy pet-job drain on `response_queue`; see the
[architecture and source-priority notes](docs/architecture.md#sourcepriority-semantics)
and [upgrade boundaries](docs/upgrade.md).

## Set up a checkout

Use Python 3.13.11, Poetry 2.2.1, and `just`. The Discord client build needs a C
compiler and the PortAudio development headers (`portaudio19-dev` on Ubuntu).
The full Linux stack also needs FFmpeg, libopus, Docker Compose, and an AMD ROCm
host for the bundled Whisper image. Use Godot 4.8 to run the desktop pet.

```sh
pipx install poetry==2.2.1
(cd client && poetry install)
(cd api && poetry install)
test -e client/.env || install -m 600 client/.env.example client/.env
test -e api/.env || install -m 600 api/.env.example api/.env
```

In `client/.env`, set the two Discord bot tokens and the guild and channel IDs.
Run LM Studio's local server with the model loaded; the bots call it directly,
and tool calls use that same loaded model. Give the bots access to the
configured chat and voice channels and enable the Message Content, Server
Members, and Presence intents for both Discord applications. Invite both
applications with the `bot` and `applications.commands` scopes: commands are
hybrid, so existing `!`/`#` prefix commands and aliases keep working while
`/name` slash commands sync in the background after ready (see the
[Discord setup guide](docs/discord-setup.md) and
[slash command notes](client/README.md#slash-and-hybrid-commands)). Set a Redis
password in `client/.env`
and use the same password, host, port, and database in `api/.env`. The sample
files use Redis database `0`. See the [environment reference](docs/environment.md)
for every variable/default and the [Discord setup guide](docs/discord-setup.md)
for application/intents/permissions.

On the Arch/ROCm setup, run `just tts-deps` from `client/` to install Kokoro
with system ROCm PyTorch and run its synthesis smoke test. See the
[client setup notes](client/README.md) for optional ComfyUI assets.

```sh
(cd client && just model)
just up
just check
```

Redis listens on `127.0.0.1:6379`, Whisper on `127.0.0.1:9191`, and the pet API
on `127.0.0.1:8100`. `just check` returns a failure if a dependency is unhealthy
or an expected process or model is missing. `just logs` detects whether the
stack is running under systemd user units or the manage_stack launcher and
follows the right source. Component selectors are `all` (default), `apps`,
`bot`, `worker`, `api`, `redis`, and `whisper` (plus `containers` for Redis +
Whisper); pass `--lines N` and `--since "30 min ago"` for journal/Compose
history, e.g. `just logs bot --lines 200 --since "30 min ago"`. Legacy aliases
`client/just up-logs`, `bot-logs`, `worker-logs`, and `docker-logs` still work.

Both root and client `just up`, `just stop`/`just down`, `just restart`,
`just status`, and `just logs` delegate to the single implementation in
`client/scripts/manage_stack.py` with the same semantics. `just restart` is a
full stop and start (containers included) from either directory; pass
`--apps-only` to restart or stop only the bot, worker, and API while keeping
Redis and Whisper running. Selectors such as `just stop bot` or `just up bot`
narrow the action. The old `client/startup`, `client/kill`, and
`client/restart` scripts remain as deprecated shims that warn and delegate to
the launcher.

Other root tasks: `just setup` installs both Poetry projects and creates any
missing `.env` files with generated shared secrets (run `just init-env` on its
own to fill only empty `.env` files); `just validate-env` checks required keys,
permissions and matching Redis/API settings; `just doctor` also checks Docker,
FFmpeg, the Whisper model and optional TTS and reports the launcher-vs-systemd
workflow with the matching log command; `just backup` writes a consistent
SQLite/Chroma/Redis snapshot and `just restore <dir>` restores it. `just lint`
and `just test` cover the client, API and root scripts, and `just verify` runs
the same checks as CI (including Godot and, with `ANDROID_HOME` set, Android).
Use `just test-client` or `just test-api` for narrower test loops.

`just stop`/`just down` stops this checkout's background processes and Compose
containers; Redis data stays in its volume. Use `just stop --apps-only` to stop
only the bot, worker, and API while leaving Redis and Whisper available.

The optional systemd user units installed by `client/just install-services`
are hardened (`UMask=0077`, `ProtectSystem=strict` with checkout/cache write
paths, `PrivateTmp`, `NoNewPrivileges`, `RestrictAddressFamilies=AF_UNIX
AF_INET AF_INET6`, `TimeoutStopSec=35`, optional `.env` loading). Do not mix
systemd and the launcher; stop one workflow before switching. Follow logs with
`just logs` (which uses `journalctl --user`/Compose in systemd mode) and add
optional resource caps such as `MemoryMax=2G` with `systemctl --user edit
<unit>`.

## Mock API for UI development

For desktop or Android UI work without Discord credentials, Redis/Docker, or
LM Studio, run the self-contained in-memory mock API:

```sh
just mock-api
# or from api/: poetry run uvicorn mock_app:app --host 127.0.0.1 --port 8100 --reload
```

`api/mock_app.py` serves the pet endpoints the clients use (`/api/health`,
`/api/status`, `/api/pet/status`, `/api/capabilities`, `/api/version`,
`/api/avatar_state`, `/api/process_query`, `/api/fetch_response`,
`/api/requests` and `/api/requests/{id}`, cancel/purge, `/api/pet/requests/{id}`,
`/api/pet/requests/{id}/speech`, `/api/tts/voices`, `/api/tts/{id}` with a valid
generated WAV, and the SSE `/api/requests/{id}/events` stream). Replies are a
deterministic echo/stub with simulated stage progression, queue positions,
quick-check cards, links, cancellation, and in-memory history; state resets
when the process restarts. The mock accepts requests without credentials and
never contacts Redis, Discord, Docker, LM Studio, or the network. Use
`just api-watch` for the real API with auto-reload on the same port.

## Run the desktop pet

Start Godot in the same shell that exports `DORF_API_URL` and `DORF_API_TOKEN`,
or open **Settings** from the prompt window or the pet's right-click menu. The
pet defaults to `http://localhost:8100`. If you set `DORF_API_TOKEN` in
`api/.env`, use the same token for the pet. The [sample pet environment](.env.example)
shows both variables. `DORF_API_URL` and `DORF_API_TOKEN` override the saved
connection on launch; otherwise the pet restores the last saved URL and
per-server token from `user://dorf_settings.cfg`.

```sh
godot --path . --editor
```

Run the main scene in the editor or use `godot --path .` after importing the
project. `just export` builds the Linux binary once the Godot export templates
are installed. `export_presets.cfg` also contains `Windows Desktop` and `macOS`
presets; see the [release and distribution notes](docs/release.md) for export
commands, artifact layout, Linux `.desktop`/icon installation, and signing
notes. The [API reference](api/README.md) describes the pet endpoints.

The desktop pet discovers `/api/capabilities` (falling back to `/api/version`)
and uses conservative local behavior when a server does not advertise optional
features. When available, the prompt window shows request stages, queue
position, elapsed time, TTS progress, server result links, quick-check buttons,
and a follow-up reference strip. Answers render lightweight Markdown (headings,
bold/italic, inline and fenced code, lists, blockquotes, links and bare URLs)
with clickable links in a scrollable view; Copy still copies the reply. The
pet has dedicated drawing frames plus blink/idle variation, hover highlight,
petting reaction on click, and a tilt/drag reaction. **Pause waiting** stops the
local wait while keeping the accepted request ID recoverable; **Cancel request**
asks the server to cancel an accepted request. **Check for reply** resumes
waiting after a pause, a timeout, or a restart. Accepted requests, per-server
transcript history, audio volume/mute preferences, and window positions persist
under `user://` (`DORF_SETTINGS_FILE`, `DORF_REQUEST_FILE`, `DORF_HISTORY_FILE`,
`DORF_STATE_FILE` and `DORF_WINDOW_FILE` override individual files). The
Settings dialog tests `/api/health`, shows server capabilities and version, and
offers opt-in desktop notifications when a hidden reply arrives (via
`notify-send`, `osascript`, or PowerShell; safe argv, bounded timeout/body).
**Test** works before saving and **Save offline** persists a connection without
the server being reachable. The connection indicator reconnects with bounded
backoff, honors `Retry-After`, and offers a manual retry. Right-click the pet
for Settings, History, Mute, Reset position, Always on top, Hide from taskbar,
About DORF (version, license, manual update check with offline handling) and
Quit; drag the pet to move it. Hidden replies show a badge on the pet and can
optionally open the prompt window when they arrive. A tray/status indicator is
enabled when Godot/OS supports it (optional `yad` fallback on Linux). Godot has
no native global-hotkey API; bind `packaging/linux/dorf-summon.sh` (or use the
`DORF_SUMMON_FILE` fallback) from your desktop environment — see
[release notes](docs/release.md#tray-taskbar-and-global-hotkey-support).

## Verify changes

`just verify` runs the client, API and root-script checks and the Godot 4.8
smoke/desktop regression; with `ANDROID_HOME` set it also runs the Android
checks. The individual commands below are available for narrower loops; the
client suite no longer needs dummy credentials exported.

```sh
just test
just test-client
just test-api
just lint
bash scripts/verify.sh godot
```

The client imports bot configuration during tests. CI and `conftest.py` supply
unused placeholder values, so a bare pytest run works without bot credentials.
To run the commands manually in a shell:

```sh
(
  cd client
  poetry check --lock && just lint && just test
)
(cd api && poetry check --lock && poetry run python -m pytest tests/ -q)
godot --headless --path . --import
godot --headless --path . --quit-after 5
python3 tests/test_desktop_pet.py
```

The desktop regression runs a local HTTP stub and takes about 35 seconds.
For the disposable Redis checks, run `just test-e2e` from the repository root
(or `bash scripts/verify.sh e2e-redis-test` for the cross-component queue test
alone). `just test-client`, `just test-api`, `just test-godot` and
`just test-android` select one suite. The Redis checks start a throwaway
`redis:8-alpine` container on a random loopback port and stop it on exit; the
end-to-end test runs the FastAPI ASGI app in the API virtualenv and stub
client workers from the client virtualenv against that Redis. The ordinary
pytest runs skip these checks.

See the [Android checks](android-app/README.md#checks-without-a-device),
[contributing guide](CONTRIBUTING.md) (pre-commit, lint/security hooks),
[upgrade runbook](docs/upgrade.md), and [review plan](docs/review-plan.md) for
test results and rollout details. `just deps-check` verifies pinned/shared
dependency bounds and lock consistency; `just version-check` checks the root
`VERSION` metadata; `python3 scripts/security_scan.py` runs the offline secret
scan. The current release is defined in `VERSION` and tracked in `CHANGELOG.md`.
