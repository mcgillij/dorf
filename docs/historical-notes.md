# Historical notes

Several planning/review notes were originally kept as untracked, git-ignored
files under `client/docs/` (the directory is ignored by `client/.gitignore`).
They are useful history for understanding earlier decisions but are **not**
current documentation and may contain stale "not implemented"/"all fixed"
claims. Do not treat them as an operator or contributor source of truth.

Tracked current docs replace them:

- [architecture.md](architecture.md) — components, flows, Redis keys, and DB
  ownership.
- [voice-pipeline.md](voice-pipeline.md) — current STT/TTS/playback pipeline
  and reconciliation of the old `modular_tts.md` planning claims.
- [environment.md](environment.md) — complete environment variable reference.
- [runbook.md](runbook.md) — symptom → checks → recovery operations guide.
- [upgrade.md](upgrade.md) — backup, upgrade order, migrations, rollback.
- [discord-setup.md](discord-setup.md) — Discord applications, intents,
  permissions, channels, and voice checklist.
- [review-plan.md](review-plan.md) — review findings status and historical
  rollout notes (the current process is in upgrade.md).

Historical ignored files observed in existing checkouts include
`client/docs/improvement.md`, `client/docs/modular_tts.md`,
`client/docs/roadmap.md`, `client/docs/voice_chat_fixes.md`, and
`client/docs/modernize_justfile_tasks.md`. If you keep a local copy, add a
dated header marking it historical rather than relying on its claims. They are
not deleted by the repository or packaging and remain outside git/backups
unless an operator copies them.
