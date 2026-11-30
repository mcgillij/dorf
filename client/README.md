# DORF client

Follow the [checkout setup](../README.md#set-up-a-checkout) and copy
`.env.example` to `.env` in this directory. The bot and Whisper worker read
this file. Exported variables take precedence.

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

The bot sends audio through Redis to `whisper_worker.py`, which defaults to
`http://127.0.0.1:9191/inference`. `WHISPER_URL` can override that endpoint.
Restart an existing STT worker after changing the URL; the Discord bot
itself does not need a restart for this port change.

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
to install. `!spack` can also serve a local image from `spack/`.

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
