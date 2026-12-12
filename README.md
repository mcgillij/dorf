# DORF

DORF runs two Discord bots with a shared voice pipeline and a Godot desktop pet.
The bots and Whisper worker live in `client/`. The pet talks to the FastAPI
service in `api/`, and both Python projects use the same Redis database.

## Set up a checkout

Use Python 3.13.11, Poetry 2.2.1, and `just`. The Discord client build needs a C
compiler and the PortAudio development headers (`portaudio19-dev` on Ubuntu).
The full Linux stack also needs FFmpeg, libopus, Docker Compose, and an AMD ROCm
host for the bundled Whisper image. Use Godot 4.7.2 to run the desktop pet.

```sh
pipx install poetry==2.2.1
(cd client && poetry install)
(cd api && poetry install)
test -e client/.env || install -m 600 client/.env.example client/.env
test -e api/.env || install -m 600 api/.env.example api/.env
```

In `client/.env`, set the two Discord bot tokens, the guild and channel IDs,
and the LLM host and API token. Give the bots access to the configured chat and
voice channels and enable the Message Content, Server Members, and Presence
intents for both Discord applications. Set a Redis password in `client/.env`
and use the same password, host, port, and database in `api/.env`. The sample
files use Redis database `0`.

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
or an expected process or model is missing. From `client/`, `just up-logs`
shows the stack logs.

From this top level, `just up` starts every service (the Redis and Whisper
containers, the whisper worker, the bot, and the API), waits for the
endpoints, and prints each component's status. `just status` prints that
status on its own, and `just restart` stops and starts everything, containers
included. Note that `just restart` from `client/` is narrower: it restarts
only the app processes and leaves the Redis and Whisper containers as they
are, so it cannot recover a stopped container.

`just down` stops this checkout's background processes and Compose containers.
Redis data stays in its volume. Run `./kill --apps-only` from `client/` to
stop the bot, worker, and API while leaving Redis and Whisper available.

## Run the desktop pet

Start Godot in the same shell that exports `DORF_API_URL` and `DORF_API_TOKEN`.
The pet defaults to `http://localhost:8100`. If you set `DORF_API_TOKEN` in
`api/.env`, use the same token for the pet. The [sample pet environment](.env.example)
shows both variables.

```sh
godot --path . --editor
```

Run the main scene in the editor or use `godot --path .` after importing the
project. `just export` builds the Linux binary once the Godot export templates
are installed. The [API reference](api/README.md) describes the pet endpoints.

## Verify changes

The client imports bot configuration during tests. In a shell without bot
credentials, set dummy values before running the suite.

```sh
(
  cd client
  export DISCORD_BOT_TOKEN=test NIC_DISCORD_BOT_TOKEN=test AUTH_TOKEN=test
  export VOICE_CHANNEL_ID=0 CHAT_CHANNEL_ID=0
  poetry check --lock && just lint && just test
)
(cd api && poetry check --lock && poetry run python -m pytest tests/ -q)
godot --headless --path . --import
godot --headless --path . --quit-after 5
python3 tests/test_desktop_pet.py
```

The desktop regression runs a local HTTP stub and takes about 35 seconds.
For the real Redis script checks, run `poetry run bash ../scripts/run-redis-tests.sh`
once from `client/` with the same dummy variables and once from `api/`.
Each run starts a disposable Docker container on a random loopback port
and stops it on exit. The ordinary pytest runs skip these checks.

See the [Android checks](android-app/README.md#checks-without-a-device) and
the [review plan](docs/review-plan.md) for test results and rollout details.
