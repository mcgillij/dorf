# DORF bug fixes and performance plan

Reviewed 12 December 2026 at `727bb53`. The original findings below describe that revision. The status tables track subsequent work. AnythingLLM workspace/session notes predate issue #6; the bots now use direct LM Studio calls with local SQLite history (see [client README](../client/README.md#chat-history)).

[Data and privacy](#a-data-integrity-and-privacy) · [API and queues](#b-api-queues-and-model-responses) · [Voice](#c-voice-and-avatar-reliability) · [Discord](#d-discord-features-and-reporting) · [Images and pets](#e-image-processing-and-pet-clients) · [Performance](#f-performance-work-and-how-to-measure-it) · [Tests and deployment](#t-tests-startup-and-deployment)

## Implementation status

**All 48 findings have local changes and regression coverage.** These changes have not been deployed. The review notes below the status tables preserve the original symptoms, priorities and source locations at `727bb53`.

| Items | Change | Evidence |
| --- | --- | --- |
| A1, F1 | A transaction adds only newly expired usage to weekly totals, separated by guild. Chart renders use independent figures and serialized plotting. | `test_metrics.py` and `test_guild_scope.py` cover successive cutoffs, reruns, legacy duplicates, rollback, migration, concurrent plots and failed renders. |
| A2 | Logging omits the reviewed private payloads. Images download after admission. The launcher rotates active captures at 50 MiB and keeps one backup. | `test_private_logs.py`, `test_manage_stack.py` and `test_setup_checks.py` check marked content, full queues, missing assets, multi-rotation writes, restart and shutdown. |
| A3, A6 | Discord permissions apply to both bots. The API derives permissions from authentication. Text memory is opt-in per server/channel (user or shared-channel scope); voice room memory is opt-in (user or room scope); pet API history is opt-in per `session_id`. All stored in local SQLite; tool calls bypass history. | `test_model_tools.py`, `test_response_limits.py`, `test_chat_history.py`, `test_memory.py`, `test_voice_jobs.py` and API contract tests inspect tool lists, forged flags, conversation scopes and history retention. |
| A4, E3, F6 | Android binds requests, history, context and drafts to the server, pauses ambiguous work, coalesces edits and saves on a background writer. Replay can recover a corrupt file. | `MainActivityTest`, `PetStoreTest` and `DorfApiTest` exercise default changes, two windows, delayed writes, rotation, malformed WAVs, focus denial and replay. |
| A5, D8, D11 | Quotes use guild and channel scope. Macros use creator IDs. Installation-wide features require the configured guild. | `test_quote_scope.py` and `test_guild_scope.py` check DMs, two servers, restricted channels, reports, rename, name reuse and legacy rows. |
| B1, B6, C1 | Invalid claims settle to a bounded failure queue. Final assistant text survives legitimate JSON references. Empty voice replies retry before delivery. | `test_tts.py`, `test_model_tools.py`, `test_voice_jobs.py` and Redis tests check interrupted settlement, a later good request, incomplete checkpoints and repeated failures. |
| B2, B3 | Text work has one budget for queueing, tools and fallback. Built-in phone checks run separately. Two synchronous model tool calls may run at once. Polling respects deadlines and disconnects. | `test_response_limits.py`, `test_utilities.py` and `api/tests/test_main.py` cover slow tools, cancellation, 50 ms budgets, blocked reads, one-time legacy delivery and later pet retrieval. |
| B4, B5, T2 | Retry identity includes mode. Speech publication checks the current attempt before writing a result. A missing WAV can be regenerated. | Both `test_redis_integration.py` suites run real Redis 8 scripts for concurrent submissions, old digests, expiry, claim recovery, duplicate Replay, stale file observations and expired attempts. |
| C2, C4 | Persona routing follows capture time. Busy queues still run recovery and retention. Whisper keeps at most 200 failed jobs. | `test_whisper_recovery.py` and Redis tests cover reordered retries, expired sessions, lease loss, busy traffic, protected audio files and bounded dead letters. |
| C3, C5, C6 | Playback allows a bounded reconnect. Avatar updates use per-operation ownership. Stop claims persist until recorded and forwarded. Unverifiable speech is suppressed after two failed stop checks. | Voice, state and playback tests exercise listener changes, overlapping image and speech tasks, cancellation, late stops and restart. |
| D1, D2, D4, D9, D10 | Fixed adventure endings, mention restoration, concurrent prestige confirmations, command error dispatch and poll cleanup. | `test_adventure.py`, `test_mentions.py`, `test_prestige.py`, `test_command_errors.py` and `test_poll_cleanup.py` include failed sends, stale reactions and actual command dispatch. |
| D3 | Rollover archives and clears the matching war in one transaction. A pending announcement survives a failed send. | `test_faction_rollover.py` checks overlapping starts, rollback and retry after restart. |
| D5, D6 | Manual and scheduled news use the same sources. Both schedulers cap jobs, scope lists and distinguish successful, partial and failed sends. | `test_schedules.py` checks weather, missing channels, partial sends, task removal and restart. |
| D7, F7 | Daily emoji counts and user totals replace misleading reports. Role sync batches level reads and skips unchanged members. Leaderboards paginate before resolving members. | Emoji, role, schedule and faction tests check complete emoji sequences, two days, one level query, failed role changes and output bounds. |
| E1, E2 | Image processing holds the queue claim through delivery. Only the matching prompt can finish. Timeouts, failed downloads and empty history cannot announce success. | `test_image_worker.py` and `test_image_delivery.py` exercise late state loading, cancellation, extreme dimensions, unrelated messages, silence and failed uploads. |
| E4, E5, T3 | Desktop polling times out and backs off. Replay can recover a late WAV independently of submission. CI now runs the desktop stub and Android checks. | `tests/test_desktop_pet.py` drives the real scene through a hung poll, lost acknowledgement, late WAV, mute and supersession. |
| F2, F3 | Empty PCM buffers expire after 30 seconds. Four independent ordered writers run activity transactions outside the Discord event loop. | `test_audio_capture.py` covers packets arriving during conversion. `test_activity_writes.py` holds a database lock while checking ordering, totals and XP cooldown. |
| F4, F5 | Summaries respect the original 15-second budget. Full reply text remains the fallback. Search combines live and cached results by URL, with six pages, three parallel downloads and a 12,000-character context limit. | `test_response_limits.py` and `test_search_limits.py` cover expired and slow work, fallback length, fresh results, page failures and offline lookup. |
| T1, T7 | Remote host tests use explicit fixtures. Log reads include stderr and report partial coverage. Host probes run at most four at a time and preserve order. | Remote, container, GPU and phone card tests cover missing hosts, malformed readings, output limits and concurrent probes. |
| T4, T5, T6 | Readiness checks require Redis, honor the configured Whisper URL and use an overall timeout. Local status checks the API process. Unit installation renders current paths. | `test_setup_checks.py` and `test_install_services.py` check stalled HTTP, wrong PID and two checkout locations. Staged units passed systemd verification. |

### Verification results

The [root checks](../README.md#verify-changes) and [Android checks](../android-app/README.md#checks-without-a-device) ran on clean exports without local secrets. Test names above refer to [client tests](../client/tests/) unless otherwise indicated.

| Check | Result |
| --- | --- |
| Ruff and Python suites | Ruff passed. 346 client tests and 34 API tests passed. The client emitted 71 dependency warnings. |
| Disposable Redis 8 | All 13 tests skipped by the offline suites passed separately, four client and nine API. |
| Android | Six loopback preflight tests and 36 JVM tests passed. The debug APK built. Lint found zero errors and two existing warnings. The project retains target SDK 35. The flagged background belongs to an inflated result row inside a panel. |
| Godot 4.8 | Headless import, five-frame smoke test and loopback scene regression passed. |

In synthetic probes, a 25 ms timer fired at 26 ms while a 48-message burst waited on a metrics write lock. Eight simulated 40 ms host probes took 321 ms sequentially and 80 ms with the shared pool. Six simulated 40 ms page fetches took 82 ms with three workers. The idle-buffer probe released all drained buffers after 31 seconds. These are local measurements. They do not establish production latency, phone frame timing or live answer quality.

### Rollout notes

1. Back up the SQLite files and verify [guild and channel settings](../client/README.md#discord-data-and-schedules). Unscoped legacy quotes and weekly metrics remain stored but hidden. Unscoped schedules stay paused. Review their destination before restoring them. Existing XP, faction, lifetime emoji and preference data remain installation-wide.
2. Set `OWNER_DISCORD_ID` to grant one Discord user access to diagnostics. Authorized replies are visible to the channel. See the [current diagnostic tool settings](../client/README.md#diagnostic-tools).
3. Update the bot and Whisper worker together before the [API](../api/README.md#configuration). The API now checks worker readiness before accepting new text jobs. The phone checks use `pet_check_queue`. Drain this queue before reverting to an older worker. Mobile speech retries have a 15-second cooldown after failed synthesis.
4. Review historical logs separately. Previously purged metrics require an independent backup. No production records or running services were changed. A crash between a successful war notice and acknowledgement may repeat the notice. A failed final avatar write can leave stale state until another write or expiry.

Live Discord, deployed model history, GPU and audio hardware, ComfyUI, physical Android devices, Tailscale and hosted CI were outside local verification. Use the [phone acceptance checks](../android-app/README.md#phone-acceptance-checks) during rollout.

## Original batch plan

| Batch | Work | Exit check |
| --- | --- | --- |
| 1. Small independent fixes | T1, A1, A2, D1 and D2. Split the test fixture, metrics, logging and command changes into separate reviews. | Clean client suite passes. Two daily runs preserve both days. Logs contain no attachment data. Adventures reach rewards and mentions round-trip. |
| 2. Separate private and shared work | A3–A6. Decide tool access, conversation scope and legacy data handling before migrating anything. | Test two users, two channels and two servers. No request, retained history or tool authorization crosses the agreed boundary. |
| 3. Make replies reliable | B1–B6 and C1–C6. Add T2 before changing queue scripts. Start with blank responses, invalid claims and reconnects. | Interrupt, replay and reorder jobs. Each valid request finishes once or records a reason for failure. The next request still runs. |
| 4. Repair individual features | D3–D11, E1–E5 and T3–T7. Faction rollover merits an earlier standalone fix if a war is active. | Each feature has a regression test for the trigger below. Clients recover without submitting the same prompt again. |
| 5. Measure and tune | F1–F7. Start with the reproduced figure leak and retained audio buffers. Profile the rest before changing concurrency. | Compare the same workload before and after. Record memory, latency and failed work alongside throughput. |

## Original review evidence and limits

Three reviewers covered voice, Discord features, and the Android and Godot clients. A second pass covered image processing and deployment. The integration review traced the API, Redis handoffs, model calls, tools, and CI. Tests ran against a temporary export of the tracked files with dummy configuration. No running stack was changed.

| Check | Result |
| --- | --- |
| Client Ruff, same paths as CI | Passed |
| Client pytest without a local `.env` | 193 passed, 1 failed, 71 dependency warnings. With `SSH_HOSTS=ryzen`, 194 passed. See T1. |
| API pytest | 26 passed |
| Android preflight | 6 passed using local loopback |
| Android offline debug build, JVM tests and lint | Build passed, 26 tests passed, 0 lint errors. Two warnings cover target API age and possible overdraw in `result_row.xml`. |
| Godot 4.8 headless import and five frames | Passed. No script or engine errors. This ends before the first normal state poll. |

**Reproduced** indicates a test, isolated probe or synthetic fixture. Other findings follow from the cited code paths. Conditional cases state their prerequisite. Timings and memory figures below describe those probes only. No production throughput was measured. Live Discord, Redis scripts, Whisper, model backends, GPU synthesis, ComfyUI, real phone playback and Tailscale were outside the test run.

**P1** covers lost data, unintended access or failed core flows. **P2** covers narrower correctness and reliability issues. **P3** covers lower-impact improvements. File references use the reviewed revision. Short Python paths such as `workers/audio_worker.py` are relative to [client/bot](../client/bot/). Kotlin filenames refer to the [Android package](../android-app/app/src/main/java/com/mcgillij/dorf/). Other paths start at the repository root.

## A. Data integrity and privacy

### A1 · P1 · Daily aggregation erases earlier days of the same week

**Reproduced.** [metrics.py](../client/bot/metrics.py#L116) lines 116–156 group only raw events older than seven days, replace the entire affected week, then purge those raw events. Two events on Dec 1 and 2 processed at successive cutoffs left **one archived event and zero raw events**. The second run had no way to rebuild the first day.

Merge only newly expired counts and delete those same rows in one transaction, or roll up whole completed weeks after the retention window. Handle null message names explicitly. Test successive cutoffs, rerunning the same cutoff, multiple types, year boundaries and rollback. Preserve existing totals during migration. Previously purged events would require another source such as a backup.

### A2 · P1 · Private images and model output reach logs

[sdcog.py](../client/bot/sdcog.py#L112) lines 112–120, 150–205 and 597–651 interpolate the queue payload, including DM image bytes and prompts, before checking assets. A synthetic 1 MiB byte sequence expanded to about 3 million characters. `lms.py:176–197,301–311,343` also logs model inputs, tool output and answers. `log_config.py:11–26` sends INFO to a rotating file and stderr. `client/scripts/manage_stack.py:188–198,231–233` appends stderr to another file without rotation.

Log request ID, byte count, stage, duration and outcome. Bound the launcher's log retention. Capture logs for success, missing assets and errors with marked test data and assert no prompt, signed URL, tool payload or image bytes appear. Review existing log retention separately before deleting any historical records.

### A3 · P1 · Discord tool access depends on which command receives the question

`services.py:12–36` checks the configured owner. `bots.py:225–258` and `processing.py:33–49` queue ordinary Discord text without an authorization decision. `workers/process_response_worker.py:81–109` applies tool routing to those messages as well as pet requests. `lms.py:336–350` supplies the full registry in `tools/registry.py:29–41`, including host status and container logs. The model decides which tools actually run.

Select permitted tools from trusted caller context before model invocation. Preserve that decision through the queue and default older, unlabelled jobs to a limited set. Cover both bots, owner and non-owner, authenticated and legacy pet modes, and omitted caller metadata with mocked tools. Assert the tool set itself, independent of generated wording.

### A4 · P1 · Android can resume a prompt against a different server

`PetStore.kt:18–35,54–60` stores a global draft and pending record. `PendingRequest.kt:5–23` carries no server. If the user relies on the bundled default and an upgrade changes it, `MainActivity.kt:121–132,201–208` can resume unacknowledged work within the retry window. `DorfApi.kt:71–79` then sends the old prompt and context to the new endpoint. Explicit server changes clear pending work but retain the draft alongside the new server's context (`MainActivity.kt:599–612`).

Persist the normalized origin with each request, scope drafts by server, and pause ambiguous legacy records for confirmation. Test a default change, an explicit switch, switching back and a same-server rotation. A mismatched origin must make zero automatic requests.

### A5 · P1 · Quotes have no audience boundary

`quotes.py:15–60,64–157` stores one global collection. Reactions can save content from restricted channels and DMs. Search, list, random selection and deletion lack source visibility checks. Delete checks moderation rights only in the calling context.

Choose a designated quote channel or store guild and channel scope and enforce visibility for all reads and moderation. Apply the same policy to manually added quotes and duplicate detection. Test two guilds, a private channel, DMs and unknown legacy rows. Avoid assigning old rows to a public audience by default.

### A6 · P1 if history is retained · Private and public model calls share a session

Superseded by issue #6 and issue #4 V1: the AnythingLLM workspace client was replaced with direct LM Studio calls and local SQLite chat history. Memory is opt-in (off by default): text conversations can be user- or channel-scoped, voice rooms user- or room-scoped, and pet API calls scoped by explicit `session_id`, with configurable count/age/character limits, idle-session TTL, commands, and periodic retention. The historical notes below describe the original `727bb53` revision.

`constants.py:78–80`, `bots.py:307–312`, `utilities.py:198–209`, `workers/process_response_worker.py:81–109` and `pipelines/unified.py:230–235` pass a constant session ID within Derf's workspace across pet, Discord text and voice requests. The backend's history behavior was not exercised. Cross-user recall remains unverified.

Check the deployed history setting with synthetic conversations. Give each agreed audience a separate session or use stateless pet calls with explicit context. Assert outgoing IDs for two private requests, two Discord channels and a same-channel follow-up. Nic has its own workspace and also uses a constant ID.

## B. API, queues and model responses

### B1 · P1 for affected queues · One invalid job can block all later replies

**Reproduced with a mock queue.** A mobile context missing `answer` raised the same `KeyError` on two attempts, with zero settlements and zero new claims. `workers/process_response_worker.py:64–93,135–145` reads context outside its validation block. `workers/speech_queue.py:31–36` always takes the pending item first. The current API rejects this payload, so this requires stale, malformed or independently produced queue data.

Validate all fields before writing the working stage. Move invalid records once to the bounded failure queue, report a failed mobile result when the ID is valid, and retain retries for transient infrastructure faults. Test a malformed claim followed by a valid one and a Redis interruption during settlement.

### B2 · P1 · A single slow tool call can outlive several callers

`processing.py:28–29,69–83` allows 120 seconds and `api/main.py:47–49` defaults to 125. The serial worker in `workers/process_response_worker.py:93–109,135–145` can wait 300 seconds for tools (`lms.py:20–21,180–192`), then fall back to two 60-second model attempts and a one-second delay (`utilities.py:14,211–242`). Queue time is extra. Derf shares its text worker with both pets, including quick status cards.

Record enqueue time, queue wait and execution time separately. Carry one deadline through retries and fallback. Bound outstanding model work even when the caller times out. Consider a separate bounded consumer for quick checks, preserving the single-consumer claim invariant of each queue. Test a stalled tool followed by a quick card, Discord timeout behavior and late pet retrieval.

### B3 · P2 · Polling overshoots deadlines and repeats work

**Reproduced.** A 50 ms budget took 502 ms with mocked Redis. `api/main.py:245–270` makes an `MGET` and a legacy `GETDEL` per miss, then sleeps a full 500 ms. A default unanswered request can issue roughly 500 Redis commands. There is no explicit disconnect check. `utilities.py:121–144` also checks deadlines only between reads, with unbounded socket reads configured in `redis_client.py:6–20`.

Clamp sleeps and I/O to the remaining budget. Use separate timeouts for short operations and intentionally blocking queue reads. Stop work after disconnect and measure missed polls per request. Preserve retryable pet reads and one-time legacy consumption. Test a hung read, a 50 ms budget, a cancelled request and two concurrent legacy readers.

### B4 · P2 · Retry identity ignores which client submitted the request

**Reproduced at the Redis call boundary.** The same key and question sent as desktop and Android produced the same submission key and digest but different payloads (`api/main.py:35–45,133–166`). The Lua replay branch returns the old ID without creating the other client's stage or speech behavior. Random key collisions are unlikely. This matters when a caller deliberately reuses a key across modes.

Include the client mode in the identity and return a conflict for changed semantics. Preserve compatible retries for the current one-hour window during rollout. Test both client orders, changed context and concurrent identical submissions against the real script.

### B5 · P2 · A missing WAV can prevent speech regeneration

`api/main.py:196–218,221–242` accepts a speech request when a cached path exists in Redis, even if the file has disappeared. The following download says unavailable. A failed marker also suppresses a new job until expiry. `workers/process_response_worker.py:207–222` skips existing keys. Cached audio lasts ten minutes, while mobile text lasts an hour.

Define a retry delay for failed synthesis. For missing files, invalidate only the matching stale value and reconcile the pending marker without duplicating active work. Distinguish Redis failure from pending synthesis. Test file removal, simultaneous Replay taps, a transient failure and cached success.

### B6 · P2 · Valid tool answers are discarded by keyword

**Reproduced.** `lms.py:353–369` converted “The health endpoint returns JSON.” into “No valid response found.” It filters by substrings and combines text from multiple messages. Select the final assistant text by message role and part type. Route genuinely empty results through the failure path. Test legitimate mentions of JSON and function calls, intermediate tool messages and missing final output.

## C. Voice and avatar reliability

### C1 · P1 · Empty model responses are recorded as delivered

**Reproduced.** A fake model returning an empty string produced `chat_sent=true` and `completed=true`, with zero sends or speech jobs. See `utilities.py:218–221`, `pipelines/unified.py:55–73,221–237,257–280` and `workers/voice_queue_processor.py:150–165`. Reject missing or blank text before checkpointing. Handle previously saved blank, incomplete checkpoints. Verify empty then valid yields one reply, and repeated blanks exhaust bounded retries with a recorded failure.

### C2 · P1 · Retried speech can change the next speaker

**Reproduced with fake Redis.** Delivering a newer Nic turn, then an older retried Derf turn, sent the next unnamed follow-up to Derf. `client/whisper_worker.py:31–36,57–68,632–651,729–775` puts retries behind newer work and updates the session for a fresh 60 seconds by default at dispatch. Old audio can also reopen a conversation.

Store capture time alongside the persona. Compare it atomically on dispatch, expire from capture, and prevent an earlier unnamed turn from inheriting a later session. Preserve prepared routes and the legacy WAV timestamp fallback. Test reordered retries, expired sessions, restarts and ordinary follow-ups.

### C3 · P1 · Fresh queued speech can disappear during reconnect

`bots.py:278–293,317–351` starts consumers before voice reconciliation completes. `voice_session.py:78–88` treats a connecting client like an empty room. `workers/audio_worker.py:57–64,129–132` then removes even a completed audio file and settles the job. `workers/voice_queue_processor.py:119–126` can finish with chat only.

Separate room occupancy from connection readiness. Allow a bounded reconnect for fresh speech, rechecking expiry, room, listeners and stops before playback. Simulate a delayed join with pending audio. Verify one playback after recovery and none after a stop, move, expiry or empty room.

### C4 · P2 · Whisper recovery and retention require silence

`client/whisper_worker.py:481–505,528–568,598–612` runs maintenance only after a ten-second empty read. Recovery also needs more than 120 seconds since the last job by default. Steady traffic can leave failed claims stranded and delay WAV, transcript and article cleanup. The final failure path at lines 31–36 and 632–650 never trims `whisper_dead_queue`.

Check monotonic maintenance deadlines between jobs. Protect queued and active files, preserve lease ownership and cap failed records with an agreed retention policy. Feed a continuously busy fake queue with one failed handoff and verify recovery, bounded storage and no duplicate dispatch.

### C5 · P2 · Avatar state can stick or disrupt delivery

**Reproduced.** A filtered `!derf` message and a listener leaving after enqueue each left only a thinking update. `bots.py:230–240` returns before cleanup. `workers/voice_queue_processor.py:133–168` delegates cleanup after enqueue, but synthesis and early playback exits can skip it. `statemanager.py:17,49–71` retains state for an hour. SQLite errors can also abort playback at `workers/playback_worker.py:99–105,181–195`.

Filter before changing state. Give active operations ownership of their state, release it on every terminal path and keep optional state writes from breaking playback. Test two overlapping replies, exceptions, cancellation, no listeners and a failed state write.

### C6 · P2 · A stop can be lost across a worker interruption

`workers/voice_control_worker.py:35–67` removes a command before persisting the stop cutoff and forwarding any all-persona request. A crash or failed Redis write in that gap can leave only an in-memory cutoff. `workers/stop_flags.py:28–36` also treats a failed lookup as no stop. Keep immediate local interruption, retain the claim until its durable effects succeed, and define a bounded retry on lookup failure. Test a restart at each handoff, duplicate stops and a newer request that must still play.

## D. Discord features and reporting

### D1 · P1 · Adventures can end before the story and XP award

**Reproduced with the installed prediction type.** `adventure.py:13–17,50–57,183–198` passes the raw prediction into a string splitter. The final story raises on `.strip()` before XP is attempted. Earlier turns format the prediction into a string. Normalize the response to nonblank text in `_respond`. Simulate three wins and three losses, including a long ending. Check final chunks, a single XP attempt, cooldown handling and release of the active quest.

### D2 · P2 · Mention restoration adds extra brackets

**Reproduced.** `utilities.py:83–104` replaces a placeholder with `<@123>` and then wraps its inner ID again, yielding `<<@123>>`. Use one pass that recognizes placeholders, complete mentions and mapped bare IDs. Test all three together, repeated mentions and unmapped IDs.

### D3 · P1 · Faction rollover can erase a war

`faction.py:567–594,600–660` allows a new war once seven days pass, even before the five-minute finalizer archives the old one. The finalizer also awaits a message before clearing state. A new start during that wait can be cleared by the old finalizer. The channel is selected by the literal name `bot-spam`. The error callbacks at lines 692–702 log continuation without restarting a failed loop.

Archive and reset the matching war together, keyed by its start or ID. Finish an expired war before accepting a new start. Notify the configured channel after commit and retry notification independently. Test simultaneous start and rollover, missing channels, failed sends, the next scheduled tick and a restart. Verify one history entry per faction and an intact new war.

### D4 · P2 · Two confirmations can grant prestige twice

`leveling.py:415–449,461–495` checks eligibility before waiting. Two prompts can accept the same “yes” and both increment prestige unconditionally. Make the update conditional on current eligibility and expected prestige. Only the winning transaction should grant roles and announce success. Test two prompts, one reply, a stale reaction and a timeout.

### D5 · P2 · Manual and scheduled news disagree

`news.py:69–92,269–274` reads topic then source, but the manual command unpacks them backwards. `tools/searxng_search.py:119–126` expects source first. The scheduler also accepts location-only users at `news.py:143–159` and exits before weather at lines 52–60. Share the fetch path and either support weather-only schedules or reject them at setup. Assert the same search arguments for both paths and a useful outcome with just a location.

### D6 · P2 · Scheduled jobs can report delivery that never happened

`news.py:62–67,115–135` swallows missing channels and send failures, then advances `last_run`. `insulter.py:36–66` also advances it for missing channels and has no equivalent to the five-task limit in `news.py:161–170`. Each row starts a recurring coroutine in `scheduled_base.py:75–96`. Record delivery separately from attempts, bound recurring work consistently and define restart behavior for existing tasks. Test failed and partial sends, user limits, task deletion and restart without duplicate delivery.

### D7 · P2 · Emoji reports rank the wrong users and misdate activity

**Reproduced.** In `emoji.py:106–153`, limiting user/emoji pairs before summing ranked a user with 10 ahead of one with 6 + 6 at limit 1. A negative limit returned all rows. Rank users by total first, clamp the requested count to 1–25, then load each winner's top three. Lines 190–203 count code points, missing flags and splitting joined emoji. Test flags, families, modifiers and custom Discord emoji in both usage and faction scores.

`metrics.py:205–224` assigns lifetime counts to the most recent use date because `emoji.py:23–30,44–80` retains only one row per pair. Store daily buckets going forward or relabel the report. Verify two days of activity and do not infer historical dates from lifetime counts.

### D8 · P2 · Macro ownership follows a mutable name

`macro.py:37–38,50–65` stores and compares the string form of the author. A rename can remove the creator's ability to manage a macro. Store the numeric user ID. Keep moderator management for legacy rows whose owner cannot be established. Test renaming, name reuse, moderators and separate guilds.

### D9 · P2 · Command errors have two handlers

`bots.py:191–218,243–266` handles cooldowns both locally and globally. In the installed command dispatcher a local return still permits global dispatch, while a local re-raise can bypass it. Consolidate handling. Exercise actual dispatch for Derf and Nic with a cooldown, missing argument and unexpected exception. Expect one user response and one diagnostic for unexpected faults.

### D10 · P2 · Poll cleanup depends on a successful edit

`poll.py:19–41,45–71,81,132–136` registers state before the initial send and removes it only after the final edit. A deleted message, missing channel, failed send or cancellation leaves state behind. The view has no timeout and disabling buttons does not explicitly stop it. Ensure cleanup and stop the view on every exit. Test each failure, normal completion and a late vote.

### D11 · P2 · Guild features also process private messages

`leveling.py:265–279`, `emoji.py:39–80`, `faction.py:239–311` and `metrics.py:55–114` accept activity outside the configured guild. Some tables lack guild scope and several metrics queries aggregate globally. `faction.py:313–364` assumes a guild even in DMs. Schedules are also listed globally in `scheduled_base.py:213–219` and posted to a configured channel. Apply the scope chosen in A5 to listeners, commands, reports and moderation. Keep intended DM features working. Test one DM and two guilds with overlapping users.

## E. Image processing and pet clients

### E1 · P2 · The sole image worker can exit during cleanup

`sdcog.py:94–118,131–138,213–218` captures the state manager once, although it loads later in `bots.py:81–84`. When present, a failing idle write escapes the worker before `task_done()`. Resolve the optional dependency per job, isolate its failures and always finish queue accounting. Test late cog loading and a failed reset followed by a second job. Also clamp each dimension in `sdcog.py:741–761`. A synthetic 2048 × 1 input scaled to 1024 × 0. Test both orientations.

### E2 · P2 · Image jobs can signal success too early or stall on failure

`sdcog.py:425–478` accepts any execution success, logs terminal errors as unexpected and can wait an entire receive timeout past the overall deadline. Lines 403–410 accept error bodies as image bytes. Lines 345–362 launch sends in the background and announce completion even with no output. Match the current prompt ID, recognize terminal failures, clamp waits, validate downloads and await successful delivery. Feed a fake socket an unrelated completion, error, silence and valid result. Test empty history, HTTP failure and failed upload.

### E3 · P2 · Android Replay can keep opening an invalid WAV

`DorfApi.kt:110–143` checks the container header and length. `MainActivity.kt:358–365,386–390` prefers an existing cache file. `PetAudio.kt:29–55` reports a decode error without invalidating it. A header-shaped file without playable data can therefore block subsequent re-downloads. Evict only on file or decoding failures, preserving good audio on focus denial. Test invalid bytes followed by valid PCM and repeated offline Replay.

### E4 · P2 · Desktop state polling can stay busy indefinitely

`bot.tscn:51–55` gives the state request no finite timeout. `bot.gd:75–86,107–111` skips each subsequent half-second tick while the addon awaits completion (`addons/awaitable_http_request/awaitable_http_request.gd:32–42`). Give the poll its own short timeout, back off during outages and recover the normal cadence after success. Test a hung first request, a working second request, and an independent prompt while polling.

### E5 · P2 · Desktop Replay cannot recover late speech

`bot.gd:218–256,270–282` stops downloading after a 30-second budget and requires a local stream to enable Replay. The worker can serve a completed WAV for 600 seconds (`workers/process_response_worker.py:32,207–222`). Keep the answer ID available for a manual retry after a transient failure. Preserve mute, stop and supersession checks. Test readiness at 31 seconds, a newer prompt during download and a terminal failure without resubmitting text.

## F. Performance work and how to measure it

Use identical fixtures, configuration and hardware for both runs. Record the workload size and at least median and p95 latency for repeated operations. Report failures, retries and dropped work so reduced output cannot masquerade as a speedup.

| ID | Finding and evidence | Proposed change and acceptance check |
| --- | --- | --- |
| F1 · P2 | **Reproduced.** `metrics.py:162–185` creates a figure, lets pandas create another and closes only the current figure. Three renders left 1, 2 and 3 figures open. | Pass an explicit axis, save and close the exact figure in cleanup, and serialize shared plotting state. Open figure count should return to baseline after successful, concurrent and failed renders. |
| F2 · P2 | **Reproduced.** `voice_session.py:155–161` and `audio_capture.py:147–203` retain 4 MiB for each member and audible persona combination. Three tiny writes across silence, Nic and Derf left 12 MiB allocated for one member after draining. | Evict idle buffers under the existing lock or grow storage up to a bound. Measure retained bytes and peak memory across room sizes. Confirm no dropped frames when packets arrive during conversion. |
| F3 · P2 | `db.py:26–40` sets a five-second busy timeout. Synchronous SQLite work in `metrics.py:55–114`, `leveling.py:177–218`, `emoji.py:44–80` and `faction.py:266–311` shares the bots' event loop. | Measure loop delay during a message burst with a held write lock. Move complete transactions to bounded background workers with their own connections and explicit close. Verify exact counts, XP cooldown and ordering under contention. |
| F4 · P2 | `pipelines/unified.py:18,95–116` waits 15 seconds for a serial summarizer that can spend 60 seconds on one request (`utilities.py:14,161–187`, `workers/process_summarizer_worker.py:18–49`). Late work delays the next summary. | Pass a deadline, skip expired jobs and budget the backend call accordingly. Measure queue age, useful summaries and spoken fallback length during slow inference. Decide whether to shorten fallback speech while preserving full chat text. |
| F5 · P2 | `chroma.py:100–111` always runs live search after vector lookup and concatenates results. `tools/searxng_search.py:45–109` downloads, extracts and indexes qualifying pages serially. One live-search exception can discard usable local results. | Deduplicate URLs, cap pages and context, isolate per-page failures and benchmark bounded parallel downloads. Keep fresh results for time-sensitive questions. Compare latency, unique sources and answer quality on repeated, fresh and offline queries. |
| F6 · P2 | `MainActivity.kt:147–154,285–307,339–355` and `PetStore.kt:18–20,58–60,70–107` enqueue draft writes per edit and synchronously commit submission, acknowledgement and history on the UI thread. History is decoded and rewritten for up to 20 entries. | Measure slow-storage frame delays. Coalesce draft writes and serialize durable saves off the UI thread. Preserve save-before-submit, recovery after acknowledgement and edits made while an answer arrives. |
| F7 · P3 | `leveling.py:93–152` reads each member separately, removes and restores already-correct roles and counts handled failures as successes. `faction.py:451–475` looks up every member before truncating. Labels can push the final field past the limit. `quotes.py:111–157` and `news.py:195–210` also build oversized messages. | Batch level reads, send only changed roles, report skipped and failed updates, and paginate before member lookups. Check calls per member, zero mutations for correct roles, forbidden updates and final formatted lengths with long names. |

Two further savings fit existing fixes. In A2, queue attachment references or reserve capacity before downloading (`sdcog.py:597–651`). A full queue should perform zero attachment reads. In B2, compare sequential host checks in `tools/remote.py:78–93`, `tools/docker_status.py:63–74` and `tools/gpu_status.py:84–109` with bounded parallel checks. Preserve display order and partial results. A malformed numeric GPU reading at lines 71–74 should mark only that host unavailable, including on the phone's combined card (`tools/pet_cards.py:45–57`).

## T. Tests, startup and deployment

| ID | Finding | Proposed work and verification |
| --- | --- | --- |
| T1 · P1 | **Reproduced.** `client/tests/test_container_logs.py:27–38` mocks command execution but relies on host discovery returning `ryzen`. `tools/remote.py:21–34` defaults to local only and excludes the current hostname. CI supplies no SSH hosts. | Stub discovery with a local and a synthetic remote host. Keep a separate local-only case. Run all client tests with no `.env`, with other hosts and with the expected name matching the machine. Do not change production defaults to satisfy a fixture. |
| T2 · P2 | `api/tests/test_main.py:100–153` mocks script results and `client/tests/test_tts.py:42–64` simulates publication. These tests cannot validate the actual Lua operations, expiry or competing claims. | Add an isolated disposable Redis test job matching `client/docker-compose.yml`. Run concurrent submissions, conflict and expiry, duplicate speech requests, lost acknowledgements and claim recovery. Assert queue lengths and result lifetimes. Keep the existing offline tests. |
| T3 · P2 | `.github/workflows/ci.yml:10–108` omits Android and stops Godot after five frames. This leaves request recovery, polling and playback transitions untested in CI. | Add Android preflight, JVM, lint and debug build checks. Drive Godot with a local stub for acknowledgement loss, late speech and poll recovery. Keep physical phone and real audio checks separate. Triage the two lint warnings during the next Android compatibility pass. |
| T4 · P2 | `Justfile:35–38,56–58` counts attempts with unbounded HTTP calls, hardcodes Whisper and treats HTTP 200 as ready even for `redis=false` (`api/main.py:93–99`). The following status check can immediately fail. | Share the Redis-aware API and configured Whisper predicates in `client/scripts/check_stack.py:33–43`. Apply a monotonic deadline including per-call time. Test a hung endpoint, delayed Redis recovery and a custom Whisper URL. |
| T5 · P2 | `client/scripts/manage_stack.py:26–51` finds this checkout's API process. `client/scripts/check_stack.py:47–55` checks only bot and worker PIDs plus the HTTP endpoint. An unrelated API on the same port can mask a failed launch. | Require the expected API process for local stack status. Keep standalone remote probes independent. Extend `client/tests/test_setup_checks.py:22–38` with a healthy endpoint and missing local API PID. |
| T6 · P3 | `client/Justfile:131–135` copies the units in `client/deploy/systemd/` verbatim. All three contain checkout and Poetry paths under `/home/j`. Another clone can start the wrong tree or fail. | Render the checkout and executable paths during installation. Inspect staged units from two different roots, including a path with spaces, without starting services. |
| T7 · P2 | **Reproduced with mocks.** Successful log reads carrying only stderr produced an empty report (`tools/remote.py:59–65`). One missing container plus one unreachable host was reported as missing everywhere (`tools/container_logs.py:46–59`). | Preserve both output streams specifically for log reads. Report partial coverage when any host is unreachable. Test stderr-only output, mixed failure modes and the existing size limit. |

## Original implementation safeguards

- Write a failing regression for each chosen change first. Keep the clean export baseline reproducible using the [root checks](../README.md#verify-changes) and [Android checks](../android-app/README.md#checks-without-a-device).
- Exercise database migrations on copies. Compare row counts, aggregate totals and visibility before and after. Keep a rollback copy for changes that rewrite stored data.
- For queue changes, test old and new payloads together, preserve stop and expiry semantics and verify a restart between each side effect and acknowledgement. Avoid adding competing consumers to queues that assume one worker.
- Record which findings each change closes, its regression results and any measured performance difference. Treat policy decisions and production measurements as open until verified.
