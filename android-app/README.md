# DORF Android app

The Android app runs Dorf in a foreground screen with the existing sprites, a prompt and answer view, and local speech playback. The existing server handles prompts and generates audio.

## Build setup

Use `android-app/` for the Gradle project. The repository ignores `android/` for Godot. Gradle 8.11.1, Android Gradle Plugin 8.6.1, and Kotlin 2.1.21 are used with JDK 17, SDK Platform 35, Build Tools 35.0.0, API 26 minimum and API 35 target; the SDK is at `/opt/android-sdk`. The screen uses AndroidX `ComponentActivity` for the Activity Result API, Media3 ExoPlayer for on-device speech playback, and ZXing core for QR decoding. New runtime dependencies are `androidx.activity:activity-ktx:1.9.3`, `androidx.core:core-ktx:1.15.0`, `androidx.media3:media3-exoplayer:1.5.1`, and `com.google.zxing:core:3.5.3`. They resolve from Google Maven/Maven Central on the first online build and are then cached by Gradle; no service SDKs, analytics, or Compose/Material3 are included. Reuse the three Dorf PNGs in `assets/images/`.

Build a debug APK from `android-app/`:

```sh
ANDROID_HOME=/opt/android-sdk ./gradlew --offline :app:assembleDebug
```

Gradle may need network access for the first build to fill the Kotlin compiler cache.
The APK is at `app/build/outputs/apk/debug/dorf.apk` (also copied to `../dist/dorf.apk` by `just apk`). With the phone connected
to ADB, install it with:

```sh
/opt/android-sdk/platform-tools/adb install -r app/build/outputs/apk/debug/dorf.apk
```

## Checks without a device

Run the JVM tests, lint, and APK build from `android-app/`:

```sh
ANDROID_HOME=/opt/android-sdk ./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

The JVM tests cover authentication, recovery from saved requests, capability discovery and fallback, unified request state, server cancellation outcomes, links and markdown rendering, pin editing and replacement dialogs, saved-server switching, structured diagnostics and error categories, history search/actions/undo/persistence, WAV downloads and request polling against a loopback HTTPS server, attachment upload/query media/result-media contracts, image compression bounds, conversation-thread migration/isolation/session IDs, queued outbox migration/order/bounds/retries, media cache TTL and 404 cleanup, QR payload validation and ZXing decoding, and background polling of queued items. Robolectric tests also cover playback focus/blocks, pause/resume/seek/speed and becoming-noisy handling in `PetAudio`, the media-style playback notification/MediaSession controls, rotation continuity, background reply polling and notifications, attachment chips/picker/camera permission/upload deduplication, result image rendering and 404 handling, thread timeline/session/switch/follow-up UI, outbox list/actions/retry UI, QR scanner launch/prefill/fallback, appearance persistence and night resources, local-data tools and backup import/export, share/shortcut intents, in-app/external dictation fallback, RTL/large-font inflation, tablet two-pane layout, URL persistence, and migration from token-based connections. Add `--offline` once Gradle has cached the test and lint dependencies. The preflight CLI has its own loopback tests plus a contract test against the API readiness detail strings; it requires Python 3.11 or newer and OpenSSL. From the repository root, `just test-android` runs the preflight tests, Gradle unit tests, lint, and debug APK together.

```sh
python3 -m unittest discover -s tests
```

See the [environment reference](../docs/environment.md) for `DORF_API_TOKEN`/server setup, the [runbook](../docs/runbook.md) for troubleshooting, and the [upgrade runbook](../docs/upgrade.md) for APK/server rollout order. CI and tagged releases publish a debug-signed APK; production signing secrets are not yet configured.

## Permissions and privacy

The manifest declares `INTERNET` and `ACCESS_NETWORK_STATE` for your private server, `RECORD_AUDIO` for in-app dictation (runtime prompt), `POST_NOTIFICATIONS` for reply-ready and playback notices (runtime prompt on Android 13+), `CAMERA` for QR scanning and camera capture (runtime prompt; camera hardware is optional), `FOREGROUND_SERVICE`/`FOREGROUND_SERVICE_DATA_SYNC` for background reply completion while the app is hidden, and `FOREGROUND_SERVICE_MEDIA_PLAYBACK` for the playback permission declaration. A non-exported `FileProvider` shares only cached media/attachments and temporary camera captures with the user’s chosen save/share target. The app has no analytics or third-party SDKs; backup is disabled. Attached images, cached answer images, conversations, drafts, queued outbox items, and audio stay on this phone or your server and can be exported or cleared from **Local data** and **Recent replies**. Image bytes are never logged.

## Private connection

Use the existing Tailscale app on the phone. Keep FastAPI on `127.0.0.1:8100` and use Tailscale Serve as the private HTTPS reverse proxy. Confirm that the phone is on the same tailnet, review the access policy for this host, and enable tailnet HTTPS if needed. [Tailscale on Android](https://tailscale.com/docs/install/android) · [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

Mount Dorf at `/dorf` so another service can use the same hostname at `/`.

```sh
tailscale serve status
tailscale serve --bg --https=443 --set-path=/dorf http://127.0.0.1:8100
```

Set `DORF_TAILSCALE_LOGIN` in `api/.env` to your exact Tailscale account login and restart the API. Serve supplies the signed-in user’s identity to the loopback API. Keep `DORF_API_TOKEN` configured for desktop clients that use it. [Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

Sign in to Tailscale on the phone and open Dorf. The private build uses its bundled HTTPS URL on first launch. The full base URL, including the path, identifies the server for drafts, pending work, replies, pins, and cached audio. Changing servers hides the previous server’s work. Switch back to recover it. Per-server state includes drafts, threads, outbox, attachments, media cache, pins and audio. When an older version saved a draft or request without identifying the server, review the destination before restoring the draft or retrying the request. **Connection** shows a normalized URL preview, has a **Paste** helper and a **Saved servers** list for switching or deleting saved servers and their local data, and keeps **Test** (access and reply worker readiness) and **Save offline**. Upgrades keep the saved URL and remove the old encrypted token. **Help & about** shows setup steps, the copyable Serve command, local-data counts, privacy notes and the app/server version.

Run the preflight from a device signed in to the allowed account. This checks the same endpoint as Android without submitting a question.

```sh
env -u DORF_API_TOKEN python3 preflight.py https://your-host.your-tailnet.ts.net/dorf
```

To prefill the URL in a local debug APK, create the Git-ignored file
`app/src/debug/res/values/dorf_local_config.xml` under `android-app/`. Use your
Serve URL as the `default_server_url` value.

```xml
<resources>
    <string name="default_server_url" translatable="false">https://your-host.your-tailnet.ts.net/dorf</string>
</resources>
```

## Pet behavior

| Feature | Android behavior |
| --- | --- |
| Prompt and answer | Show the latest reply with its submitted question. When a reply arrives, clear the submitted text if the draft still matches. **Recent replies** is a `DialogFragment` list with timestamps, live search, and per-reply share/replay/follow-up/copy/pin/delete actions; deleted replies offer **Undo delete** and **Clear history** still applies to the open server. Replies render lightweight Markdown emphasis/code, clickable web links, result `links` from the server (open in the browser with Android Intents), and a **Copy code** action when code is present. Tap a truncated question or reference to expand it. Each server keeps its own memory session ID and sends it as `session_id` with `/api/process_query`. |
| Capabilities | The app reads `/api/capabilities`, falling back to `/api/version`, and uses conservative local behavior when a server does not advertise optional features. Advertised limits set the prompt maximum and follow-up bounds; advertised desktop quick-check definitions label pins. Capability results are cached per server and refreshed by **Test** and server saves. |
| Pinned questions | Pinned items are stored as canonical IDs mapped to localized labels. **Service health** and **GPU load** appear below the prompt even while a draft is present; tapping a pin fills the prompt without sending. Each pin has a visible **×** unpin button and **Manage** opens the pin editor. Pin questions from replies, up to three per server. |
| Conversations & threads | Each server keeps a list of conversations, each with its own server `session_id`. The conversation header shows the active title and opens a list to switch, create, rename, or delete threads; a chat-like timeline shows user and assistant turns with timestamps, attachment counts, result images, and **Ask about this** on every assistant turn. New prompts use the active thread’s `session_id`; legacy flat history and memory sessions migrate into the default thread, and recovered pending requests switch back to their bound thread. |
| Follow-ups | Tap a measurement or **Ask about this** on a current, saved, or timeline turn. The next question includes a local copy of that reply and its readings, even after the server copy expires, and uses that turn’s conversation session. **Remove** starts a standalone question. |
| Images | **Attach image** uses the system document/gallery picker and **Camera** uses the camera with a FileProvider capture file (both through Activity Result API). Selected images are resized to at most 1600px, EXIF-rotated, flattened to JPEG and compressed under a 2MB bound before being stored privately per server. Chips show preview/remove controls. On send each attachment uploads once to `POST /api/attachments`; uploaded IDs and expiry are persisted with the request and reused on retry, and `attachments` is sent to `/api/process_query` (up to 4). Replies with `media` render thumbnails in the answer panel and timeline; tapping opens a preview with Share, Save, and Download again. Images are cached per server for 24 hours and 404s remove the stale cache entry. |
| Dictation | **Dictate** uses in-app `SpeechRecognizer` with partial results when recognition is available, requesting `RECORD_AUDIO` at runtime. Tap **Stop dictating** to cancel. If in-app recognition is unavailable, fails, or microphone permission is denied, the app falls back to the phone's speech recognition app and adds the result to the prompt. Review the prompt before tapping **Send**. |
| Safe wait, pause and cancel | Send a fresh `Idempotency-Key` to `/api/process_query` for each new prompt. Keep the submitted text and key until the API acknowledges it. After acknowledgement, **Stop waiting** pauses the phone’s wait and keeps the request ID. **Check for reply** fetches the saved ID, including after an app restart. Sending a new question queues it in the outbox while paused prompts remain available to resume, remove or cancel. **Cancel request** (when the server advertises `request_cancel`) calls the server cancel endpoint, handles accepted, already-finished (keeps the reply checkable) and expired responses, and clears the local request when cancelled. After a retryable failure, **Retry** reuses the saved request. Editing the draft offers **Send** and **Retry previous question**. **Ask again** explicitly starts a new request for the same question. |
| Progress | While a request is active, authenticated `GET /api/requests/{id}` supplies the unified stage, queue position/depth, elapsed time, result readiness and TTS status; older servers fall back to the plain stage endpoint. The status line shows useful progress, and polling only runs while waiting with bounded backoff and `Retry-After`, then stops when idle. |
| Errors and offline work | Failures are classified (network, DNS, TLS, auth, queue full, worker offline, rate limited, timeout, server) with distinct hints in status text resources aligned with preflight. **Copy details** copies category, code, HTTP status, retry delay, server and diagnostic details. A connectivity banner shows when offline. Retryable network/service failures queue an automatic retry with exponential backoff; the pending request, attempt counter, idempotency key, attachment IDs, and thread binding persist across restarts. |
| Offline outbox | Each server keeps an ordered, bounded (20) outbox of pending prompts instead of one pending slot. The outbox panel lists count and items with status and Pause/Resume, Retry, Cancel on server (when advertised), and Remove actions. Requests keep idempotency keys, expiry window, retry attempt/backoff timestamp, attachment IDs, and thread/session binding; legacy single-pending data migrates on next write. Completed replies remove only their own outbox entry and continue to the next resumable prompt. `ReplyMonitorService` follows queued accepted requests in order. |
| Avatar | Reuse the idle, thinking, and talking frames from `bot.tscn`. Animate only while a request is active or speech is playing; idle stays on a single frame. Announce the pet state with a content description. |
| Speech | Ask the server to synthesize the mobile reply when autoplay or **Replay** needs it, then fetch `/api/tts/{unique_id}`. Retry `pending` within a short budget and stop on `failed` or `unavailable`. Cache the latest WAV privately on the phone for Replay. With **Read replies aloud** off, the phone downloads audio only when you tap **Replay**. Later replays use the cached WAV. Replay can download a fresh copy after a file or decoding error. If generation failed and the server is cooling down, wait 15 seconds before trying again. **Stop audio** cancels pending playback or stops a reply already playing. Controls add play/pause, a seek bar with elapsed/total time, and speed cycling (1.0×/1.25×/1.5×/2.0×). On devices playback uses a Media3 ExoPlayer backend behind an isolated wrapper (framework `MediaPlayer` fallback and Robolectric tests), with a framework `MediaSession` and media-style playback notification (play/resume/stop actions) on the `playback` channel. Playback pauses on audio-focus loss transiently and resumes on gain, pauses when headphones disconnect (`ACTION_AUDIO_BECOMING_NOISY`), continues through rotation via a retained ViewModel controller, and keeps playing when the app is backgrounded; finishing the screen releases it. |
| Background completion & notifications | When saved acknowledged request(s) are active and the app pauses, a `dataSync` foreground service (`ReplyMonitorService`) polls the existing request contract for the queued accepted requests and posts **Reply ready** notifications, then stops. Notifications require `POST_NOTIFICATIONS` on Android 13+ and are requested when a wait starts; if denied, the service still recovers the reply into local history. Tapping a notification deep-links to the app and opens the saved reply (switching server if needed); opening the app clears waiting/ready notifications and stops monitoring. Polling stops when requests are ready, failed, cancelled or no longer pending. |
| Appearance & local data | **Local data** shows reply/pin/server/audio-cache counts and sizes, cycles **Appearance** (System/Light/Dark; dark palette retained in `values-night` with light defaults and audited contrast), and provides **Export**/**Import** JSON for settings, drafts, pins, histories, conversations/threads, media references and cached capabilities via the system document picker (Storage Access Framework). Local attachment files and cached image files are not included in backup JSON. It also clears audio cache, prunes orphaned WAVs and images, and clears all local data (including attachments/images) after confirmation. |
| Server QR setup | **Connection → Scan QR** opens a camera-based QR scanner (Camera2 + ZXing core) with runtime `CAMERA` permission and an image-picker fallback. Valid HTTPS QR payloads are normalized through `Server.fromInput` and prefilled into the connection form; invalid/insecure payloads show an error and camera/permission failures fall back to choosing an image or cancelling. Saving adds the server to **Saved servers**; manual paste remains available. |
| System integrations | Accepts shared text via `ACTION_SEND`/`ACTION_PROCESS_TEXT`, offers static **Dictate** and **Pins** launcher shortcuts plus dynamic pin shortcuts, and registers a **Quick Settings** tile to open dictation. |
| Layout & accessibility | `sw600dp` tablets get a two-pane prompt/answer layout with independent scrolling; dialogs are width-capped on wide screens and the activity keeps `adjustResize` for IME. Avatar state, needs-attention readings and unpin controls have accessibility text/descriptions; the avatar announces state changes; RTL and large-font inflation are covered by tests. |
| App lifecycle | Save draft edits after 300 milliseconds of inactivity and flush the draft on submission, server changes and leaving the screen. Persist prompts and acknowledgements on a background writer before network calls. Preserve the current draft, attachments, and request identifiers across rotation and return to the app. Resume fetching an acknowledged reply on return. Limit submission retries to the service's one-hour key window. Activity results, permissions, and camera/document pickers use the AndroidX Activity Result API (with a legacy `onActivityResult` compatibility shim for older callers). |

## Deferred client work

The following roadmap items remain out of scope for this batch:

- **A18 landscape phones:** `sw600dp` uses a two-pane layout and dialogs are width-capped; a distinct landscape-phone two-pane variant is not provided (landscape uses wider gutters).
- **A21 full AndroidX/Material3/Compose/ViewModel:** the Activity Result API migration is complete (AndroidX `ComponentActivity` + `activity-ktx`), and playback uses a retained `ViewModel`; the app still uses framework views/dialogs rather than a full Compose/Material3 rewrite, `DialogFragment`/bottom-sheet settings, adaptive splash API, or a full ViewModel state architecture.
- **Playback deep links/background service:** the media-style playback notification and `MediaSession` controls are in place while the process owns playback; a full `MediaSessionService`/foreground playback service and Android Auto/Bluetooth headset button integration remain future work.
- **Attachment drafts in backups:** backup JSON stores conversation/history media references and thread metadata, not local attachment bytes or cached images; reattach images after restoring to a new phone.

## Phone acceptance checks

1. Verify `/dorf/api/health` on the Serve host from the phone on Wi-Fi and cellular data with Tailscale connected. Check that the URL is unreachable when Tailscale is off.
2. Install the debug APK, send a prompt, and verify the answer and WAV playback over cellular data. Confirm **Connection → Test** succeeds with the allowed Tailscale account, and **Saved servers** switches back to a previous URL with its draft and history intact.
3. Verify that the avatar animates only while waiting or playing audio, turning off **Read replies aloud** and tapping **Stop audio** each suppress a delayed WAV, and Replay uses the latest cached answer. While playing, check play/pause, seek, elapsed time and speed cycling; disconnect headphones or lose audio focus and confirm playback pauses.
4. Drop a submission acknowledgement and verify that Retry recovers the original request. Start a wait, allow the notification permission prompt, background the app (or rotate it), and confirm playback continues through rotation, a **Waiting** notification appears, and a **Reply ready** notification arrives when the server finishes. Tap it and confirm the reply opens and the notification clears; reopen and confirm polling stopped while hidden.
5. Rotate with **Connection** open and verify that the edited URL is preserved. Tap **Dictate**, allow microphone access, confirm partial/final speech is added without sending, and verify fallback to the system recognizer when in-app recognition is unavailable or permission is denied.
6. Save the connection while offline, force-stop Dorf, and reopen it. Confirm the saved URL appears. Reconnect to Tailscale and tap **Test**.
7. With a server advertising cancel/stages/capabilities, pause a waiting request, confirm **Check for reply** resumes it, cancel another request, and verify the server receives `POST /api/pet/requests/{id}/cancel`. Confirm result links open in the browser and answers with code offer **Copy code**.
8. Tap a pinned question with an unsent draft and confirm it fills the prompt without sending. Unpin it with the visible **×** button and edit pins from **Manage**. Turn on airplane mode while a request is retrying and confirm the offline banner appears.
9. Open **Local data**, cycle Appearance through System/Light/Dark, export a backup, clear the audio cache and import the backup. Share text to Dorf from another app, long-press the launcher icon for **Dictate**/**Pins** shortcuts, and add the **Ask Dorf** Quick Settings tile. Rotate a tablet or use `sw600dp` and confirm the two-pane layout.
10. Send a prompt with a gallery image and another with the camera; confirm the compressed upload, attachment chip/preview/remove, `attachments` IDs, and that retrying after a failed submission reuses the uploaded ID without a second upload. With a server returning `media`, tap the answer image and verify preview/share/save/download plus stale 404 removal after cache expiry.
11. Create a second conversation, send a prompt, switch back to the first conversation and send another prompt; confirm the timeline shows both turns with timestamps and follow-up buttons and that each conversation sends its own `session_id`. Queue two prompts while offline, inspect the outbox list/count, then test pause/resume, retry, remove and server cancel.
12. Open **Connection → Scan QR**, allow camera access, scan a valid HTTPS server QR (or choose a QR screenshot), confirm the URL preview, Save, and verify it appears in **Saved servers**. Deny camera access and confirm the image-picker/cancel fallback. While playing a reply, confirm the media-style playback notification appears with pause/resume and stop actions and that rotation/backgrounding keeps playback continuous.
