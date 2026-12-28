# Changelog

All notable changes to DORF are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). The repository version source is
the root `VERSION` file.

## [Unreleased]

### Added

- Android media/threads/outbox batch: gallery/camera image attachments with
  EXIF rotation, 1600px/JPEG compression, private per-server storage,
  `POST /api/attachments` upload with persisted IDs/expiry and retry reuse,
  `attachments` on `/api/process_query`, result `media` rendering with
  authenticated 24-hour cache, TTL refresh, 404 cleanup, preview/share/save;
  per-server conversation threads with independent server `session_id`,
  migration of legacy history/session, chat timeline with timestamps/media and
  follow-up from any turn; bounded per-server offline outbox (20 items) with
  ordering, idempotency keys, expiry, retry/backoff metadata, attachment IDs,
  Pause/Resume/Retry/Cancel/Remove UI and queued background monitoring;
  Media3 ExoPlayer playback backend (isolated with framework fallback) plus
  framework `MediaSession`/media-style playback notification controls;
  Camera2+ZXing QR server scanner with permission handling and image-picker
  fallback; AndroidX Activity Result API migration for pickers, camera,
  permissions, dictation, QR and backup import/export.

- Godot desktop pet batch 10: dedicated drawing frames plus blink/idle
  variation, hover highlight, petting reaction, and drag tilt reaction;
  lightweight Markdown answer rendering with clickable links while keeping
  Copy working; opt-in OS desktop notifications for hidden replies (safe argv,
  timeout, headless no-op); status/tray indicator when supported plus optional
  `yad` Linux fallback and summon-file global-hotkey helper; persisted
  hide-from-taskbar toggle; About dialog with version metadata and manual
  update check with offline handling; Windows/macOS export presets, Linux
  `.desktop`/icon assets, and release documentation.
- Systemd user-unit hardening (UMask, ProtectSystem strict with scoped write
  paths, private tmp, restricted address families, stop timeout, optional
  `.env` loading) plus workflow-aware `just logs`/doctor selection and the
  in-memory `api/mock_app.py` sandbox (`just mock-api`).
- Root `just test-client`/`just test-api` recipes and updated UI development
  guidance.
- Android remaining UX/platform batch: foreground `dataSync` reply monitor and
  reply-ready notifications (deep link, clear-on-open, `POST_NOTIFICATIONS`
  runtime flow), playback pause/resume/seek/speed/progress with audio-focus,
  becoming-noisy, rotation and background continuity, in-app `SpeechRecognizer`
  dictation with runtime `RECORD_AUDIO` and external fallback, `ACTION_SEND`/
  `ACTION_PROCESS_TEXT` share target, static/dynamic launcher shortcuts and a
  Quick Settings tile, System/Light/Dark appearance with light/night palettes,
  Local data management (counts/sizes, cache clear, orphan pruning, SAF JSON
  export/import, clear-all), history search/timestamps/share/replay/delete/undo,
  accessibility/i18n improvements, a `sw600dp` two-pane layout, adaptive/
  monochrome launcher icon, splash theme attributes and API 30+ edge-to-edge
  insets.

### Changed

- `client/scripts/manage_stack.py` is the single start/stop/restart/status/logs
  implementation with component selectors and `--apps-only`; root and client
  Justfiles share the same full-restart semantics, and `client/startup`,
  `client/kill`, and `client/restart` are deprecated delegating shims.

## [0.1.0] - 2026-12-27

### Added

- Initial tracked release of the DORF stack: Derf and Nic Discord bots with
  shared voice capture/playback, Whisper STT worker, modular TTS providers
  (Kokoro + Piper + fallback chains), and the FastAPI pet API.
- Godot desktop pet (idle/thinking/talking avatar, prompt history, local TTS
  playback, stop/replay controls) and Android pet app with private Tailscale
  Serve connections, saved-request recovery, and on-demand mobile speech.
- Unified request lifecycle: server-side cancel, shared request stages,
  queue position/depth, request history/purge, per-client quotas and scoped
  tokens, and capability/version discovery.
- Tools and personal-assistant features: reminders, notes/checklists,
  preferences, weather/forecasts, web/RAG search, translation, image tooling,
  quotes, macros, polls, moderation, factions, persistent adventures, emoji
  stats, and data export/import/reset tooling.
- SQLite migration ledger with pre-migration backup gate, deep health
  endpoint and `!health`/`!deadletters` admin commands, structured/request-ID
  logging, retention sweeps, and backup/restore tooling.
- Developer tooling: root `just` tasks, credential-free test suites,
  vendor-free pre-commit hooks, broadened Ruff/shell linting, coverage
  thresholds, version/dependency drift checks, environment reference and
  typed config validation, offline secret scanning, and tag-triggered release
  packaging for the Linux pet export and Android APK.

### Security

- `.env` files and credential-like files remain ignored and are checked by
  the secret scanner; CI runs non-blocking dependency audits and version
  checks.

[Unreleased]: https://github.com/mcgillij/dorf/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/mcgillij/dorf/releases/tag/v0.1.0
