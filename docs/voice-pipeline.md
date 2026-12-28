# Voice pipeline

This is the authoritative description of the current voice, STT, TTS, and
playback pipeline. Older planning notes under the git-ignored `client/docs/`
tree are historical; see [historical-notes.md](historical-notes.md) and the
reconciliation section below.

## Flow overview

```
Discord voice capture (client/bot/audio_capture.py)
  └─ WAV job JSON → whisper_queue
        └─ whisper_worker.py (singleton: whisper_worker_lock)
              ├─ claim → whisper_inflight_queue (BRPOPLPUSH / lease)
              ├─ POST WAV → WHISPER_URL (whisper.cpp :9191/inference)
              ├─ transcript → voice_responses.db (one row per trace_id)
              ├─ stop phrase/barge-in? → voice_control_{derf,nic}_queue
              └─ routed request → voice_response_queue / voice_nic_response_queue
                    └─ bot voice monitor (voice_queue_processor.py)
                          ├─ checkpoint voice_response_progress:<digest>
                          ├─ unified pipeline: LM Studio answer (+ optional chat echo)
                          ├─ split_speech_chunks() → ordered TTSJob chunks
                          └─ audio_queue / audio_nic_queue
                                └─ audio_worker.py
                                      ├─ bot.tts.synthesize() (Kokoro/Piper/fallback)
                                      ├─ WAV → Opus (ffmpeg via pydub)
                                      └─ playback_queue / playback_nic_queue
                                            └─ playback_worker.py
                                                  ├─ ordered chunk playback
                                                  ├─ stop/expiry/mute/opt-out checks
                                                  └─ Discord voice playback
```

Pet/mobile speech is a related path: the response worker synthesizes saved
replies on `pet_tts_queue` into `AUDIO_OUTPUT_DIR/pet-speech/pet_<id>.wav`
and publishes `pet_tts:<id>`; the API serves it from `/api/tts/{id}` (Android
requests synthesis on demand with `POST /api/pet/requests/{id}/speech`; Godot
polls after querying or uses the result when available).

## STT capture and routing

- `client/bot/audio_capture.py` converts captured PCM to WAV jobs and pushes
  them to `whisper_queue`. Jobs carry room/guild/channel, user, persona, and
  capture timestamps.
- `client/whisper_worker.py` is the only STT consumer. It holds
  `whisper_worker_lock` (TTL ~90s, refreshed while alive) and exits if another
  worker owns it. Claims move jobs to `whisper_inflight_queue`; a lease
  (`WHISPER_LEASE_S`, default 120s) lets a reaper requeue stranded jobs after
  a crash and reuses prepared transcripts/routes.
- Transcription posts to `WHISPER_URL` with retries
  (`WHISPER_MAX_ATTEMPTS`, `WHISPER_RETRY_BACKOFF_S`). Final failures go to
  `whisper_dead_queue` bounded to 200 entries. Hourly maintenance deletes old
  `USER_AUDIO_DIR` WAVs (`USER_AUDIO_RETENTION_HOURS`, default 24) while
  protecting queued/active files, and prunes old transcripts
  (`voice_responses.db`, 30-day sweep from `db.sweep_voice_responses`).
- Stop phrases and barge-in detection (`VOICE_BARGE_IN_MODE`: default
  `stop_phrase_only`, optional `barge_in`) push stop commands to
  `voice_control_derf_queue`/`voice_control_nic_queue`; barge-in stops also
  enqueue the spoken follow-up response. Stops forward across both personas via
  `voice_control_*` with dedupe marker
  `voice_stop_forwarded:<guild>:<channel>:<peer>:<timestamp>`.
- Routing uses capture-time comparison and per-room/user session keys
  (`voice_session:<guild>:<channel>:<user>[:captured_at_us]`), preventing a
  delayed retry from stealing a newer speaker's follow-up. Follow-up window is
  `VOICE_SESSION_TTL_S` (default 60s). Wake aliases come from
  `VOICE_WAKE_ALIASES_*` and `voice_ops.db` overrides.

## Response generation and chunked TTS

`client/bot/workers/voice_queue_processor.py` consumes
`voice_response_queue`/`voice_nic_response_queue` with the reliable
`SpeechQueue` claim/settle protocol. It validates jobs, drops wrong-room or
opted-out users, and runs `run_unified_response_pipeline` in
`pipelines/unified.py`:

1. Generate the persona answer with configured model/persona settings
   (`bot/personas.toml` + env overrides), optionally echoing the prompt/text
   transcript to `CHAT_CHANNEL_ID` when `ECHO_PROMPT_TO_CHAT` is enabled
   (default false). Long replies may be summarized via the persona summarizer
   queue with a 15-second budget; full text remains the fallback.
2. Save a pipeline checkpoint (`voice_response_progress:<digest>`) across
   retries; attempt limit 3, then `voice_response_dead_queue` (bounded 200).
3. Trim spoken text with the persona `max_spoken_chars` limit (Nic also has a
   180-character voice cap and short spoken instruction), split with
   `split_speech_chunks()` (sentence/phrase/word aware, ~120–240 character
   targets, 240 soft max/300 hard max), and enqueue ordered `TTSJob` payloads
   to `audio_queue` (Derf) or `audio_nic_queue` (Nic). Chunks carry room,
   persona, trace/unique IDs, line number, expiry, and attempt.

## TTS providers and health

`bot/tts/` provides a pluggable provider interface:

- Registry keys: `kokoro` (default neural provider, contract voice catalog in
  `shared/contract.json`) and `piper` (lightweight CPU CLI provider:
  `PIPER_BIN`, `PIPER_MODEL`, `PIPER_VOICES`, `PIPER_VOICE`, `PIPER_LANG`,
  `PIPER_TIMEOUT_S`). `TTS_FALLBACK_PROVIDER` is a comma-separated chain tried
  after the primary fails; partial outputs are removed between attempts.
- Provider capabilities expose languages, voices, speed/speaker support, and
  formats; `!voices` and `/api/tts/voices` expose the catalog. Persona voices
  are validated on warm-up; invalid voices are reported without crashing the
  bot.
- Workers warm the provider on startup and publish readiness:
  `tts_ready:<provider>` (JSON, TTL 15s refreshed every 5s, removed on
  graceful shutdown) and `tts_error:<provider>` (last bounded failure,
  TTL 300s). Pet-specific failures also write `pet_tts_error:<id>` (TTL
  600s) without overwriting `pet_tts:<id>`. Audio workers convert WAV to Opus
  for Discord; pet WAVs are written directly to `AUDIO_OUTPUT_DIR/pet-speech`.

## Playback and controls

`client/bot/workers/playback_worker.py` consumes persona playback queues with
`SpeechQueue`, enforces per-`(trace_id, unique_id)` ascending line order
(`PlaybackOrderer`), and waits up to `PLAYBACK_ORDER_GAP_TIMEOUT_S` (default 2s)
for a missing chunk before skipping it. It re-checks expiry/stop/mute/opt-out
and room membership before and during playback, allows a bounded reconnect
wait (15s) for a reconnecting bot, and records `voice_speech_published:<digest>`
handoff markers so a lost Redis acknowledgement does not duplicate synthesis
or playback. `PLAYBACK_TIMEOUT_S` bounds a playback session (default 300s).

Voice operation controls live in `voice_ops.db` and admin/user commands in
`bot/voice_admin_cog.py`: `!voice status/join/leave/skip/pause/resume`,
`mute`/`relay` toggles, `config` runtime overrides, `metrics`, paginated
`transcripts`, and per-user `optout`/`unmute`. Environment defaults include
`VOICE_RELAY_ENABLED`, `VOICE_MUTED`, `VOICE_SESSION_TTL_S`,
`VOICE_SPEECH_MAX_AGE_S`, `VOICE_BARGE_IN_MODE`,
`VOICE_WAKE_ALIASES_DERF`/`_NIC`, and `VOICE_LANGUAGE`.

## Reconciliation of historical notes

`client/docs/modular_tts.md` is an ignored planning document from 2026-09-07
that describes the original modular TTS design as **not yet wired**. It is
kept only as history. Claims that are now stale:

- It says providers are not wired and only `get_provider()`/Kokoro skeleton
  exists. Current code has wired Kokoro and Piper providers, capability/voice
  metadata, startup warm-up/health, and fallback chains.
- It describes pet TTS as only local synthesis in the response worker with a
  fixed 10-minute path and no on-demand mobile flow. Current code supports
  both Godot `pet_response` synthesized WAVs and Android on-demand
  `/api/pet/requests/{id}/speech` → `pet_tts_queue` → WAV service, with
  failure markers, retry cooldown, missing-WAV regeneration, and bounded
  cleanup.
- It predates chunked sentence/phrase TTS, ordered playback, barge-in/stop
  cutoffs, voice operations settings/opt-out, transcript persistence, and the
  multi-line `TTSJob`/`PlaybackJob` contract. Use this document and
  [architecture.md](architecture.md) for current behavior.
- Its config table lists only `TTS_PROVIDER`, legacy voices, and Kokoro device
  variables; the complete current list is in [environment.md](environment.md).
