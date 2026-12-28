# DORF documentation

Start with the [root README](../README.md) for setup and daily commands.

- [architecture.md](architecture.md) — components, request/voice flows, Redis
  queues/keys, and SQLite database ownership.
- [environment.md](environment.md) — every environment variable, defaults,
  required/optional status, and TTS dependency notes.
- [voice-pipeline.md](voice-pipeline.md) — durable voice/STT/TTS/playback
  pipeline documentation and historical-note reconciliation.
- [discord-setup.md](discord-setup.md) — Discord apps, intents, OAuth
  permissions, channel IDs, and voice checklist.
- [runbook.md](runbook.md) — operations symptom → checks → recovery guide.
- [upgrade.md](upgrade.md) — backup, upgrade order, schema migrations, queue
  format handling, rollback boundaries, and verification.
- [historical-notes.md](historical-notes.md) — status of ignored legacy
  planning notes under `client/docs/`.
- [review-plan.md](review-plan.md) — completed review findings and rollout
  history.

API reference: run the API and open `http://127.0.0.1:8100/docs` (interactive
OpenAPI) or `http://127.0.0.1:8100/openapi.json` (schema); the endpoint
summary is also in [api/README.md](../api/README.md).
