# DORF Android app

The Android app runs Dorf in a foreground screen with the existing sprites, a prompt and answer view, and local speech playback. The existing server handles prompts and generates audio.

## Build setup

Use `android-app/` for the new Gradle project. The repository already ignores `android/` for Godot. Use the wrapper and build settings from `/home/j/android_bg` as the starting point. Its Gradle 8.11.1, Android Gradle Plugin 8.6.1, and Kotlin 2.1.21 artifacts are cached locally. Use the installed JDK 17, SDK Platform 35, and Build Tools 35.0.0. The SDK is at `/opt/android-sdk`. Keep the sample's API 26 minimum and API 35 target. Start with a native Activity and XML layout, and reuse the three Dorf PNGs in `assets/images/`.

Build a debug APK from `android-app/`:

```sh
ANDROID_HOME=/opt/android-sdk ./gradlew --offline :app:assembleDebug
```

Gradle may need network access for the first build to fill the Kotlin compiler cache.
The APK is at `app/build/outputs/apk/debug/app-debug.apk`. With the phone connected
to ADB, install it with:

```sh
/opt/android-sdk/platform-tools/adb install -r app/build/outputs/apk/debug/app-debug.apk
```

## Checks without a device

Run the JVM tests, lint, and APK build from `android-app/`:

```sh
ANDROID_HOME=/opt/android-sdk ./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

The JVM tests cover authentication, recovery from saved requests, capability discovery and fallback, unified request state, server cancellation outcomes, links and markdown rendering, pin editing and replacement dialogs, saved-server switching, structured diagnostics and error categories, history search/actions/undo/persistence, WAV downloads and request polling against a loopback HTTPS server. Robolectric tests also cover playback focus/blocks, pause/resume/seek/speed and becoming-noisy handling in `PetAudio`, rotation continuity, background reply polling and notifications, appearance persistence and night resources, local-data tools and backup import/export, share/shortcut intents, in-app/external dictation fallback, RTL/large-font inflation, tablet two-pane layout, URL persistence, and migration from token-based connections. Add `--offline` once Gradle has cached the test and lint dependencies. The preflight CLI has its own loopback tests plus a contract test against the API readiness detail strings; it requires Python 3.11 or newer and OpenSSL. From the repository root, `just test-android` runs the preflight tests, Gradle unit tests, lint, and debug APK together.

```sh
python3 -m unittest discover -s tests
```

See the [environment reference](../docs/environment.md) for `DORF_API_TOKEN`/server setup, the [runbook](../docs/runbook.md) for troubleshooting, and the [upgrade runbook](../docs/upgrade.md) for APK/server rollout order. CI and tagged releases publish a debug-signed APK; production signing secrets are not yet configured.

## Permissions and privacy

The manifest declares `INTERNET` and `ACCESS_NETWORK_STATE` for your private server, `RECORD_AUDIO` for in-app dictation (runtime prompt), `POST_NOTIFICATIONS` for reply-ready notices (runtime prompt on Android 13+), and `FOREGROUND_SERVICE`/`FOREGROUND_SERVICE_DATA_SYNC` for background reply completion while the app is hidden. The app has no analytics or third-party SDKs; backup is disabled and local data can be exported or cleared from **Local data**.

## Private connection

Use the existing Tailscale app on the phone. Keep FastAPI on `127.0.0.1:8100` and use Tailscale Serve as the private HTTPS reverse proxy. Confirm that the phone is on the same tailnet, review the access policy for this host, and enable tailnet HTTPS if needed. [Tailscale on Android](https://tailscale.com/docs/install/android) · [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

Mount Dorf at `/dorf` so another service can use the same hostname at `/`.

```sh
tailscale serve status
tailscale serve --bg --https=443 --set-path=/dorf http://127.0.0.1:8100
```

Set `DORF_TAILSCALE_LOGIN` in `api/.env` to your exact Tailscale account login and restart the API. Serve supplies the signed-in user’s identity to the loopback API. Keep `DORF_API_TOKEN` configured for desktop clients that use it. [Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

Sign in to Tailscale on the phone and open Dorf. The private build uses its bundled HTTPS URL on first launch. The full base URL, including the path, identifies the server for drafts, pending work, replies, pins, and cached audio. Changing servers hides the previous server’s work. Switch back to recover it. When an older version saved a draft or request without identifying the server, review the destination before restoring the draft or retrying the request. **Connection** shows a normalized URL preview, has a **Paste** helper and a **Saved servers** list for switching or deleting saved servers and their local data, and keeps **Test** (access and reply worker readiness) and **Save offline**. Upgrades keep the saved URL and remove the old encrypted token. **Help & about** shows setup steps, the copyable Serve command, local-data counts, privacy notes and the app/server version.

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
| Follow-ups | Tap a measurement or **Ask about this** on a current or saved reply. The next question includes a local copy of that reply and its readings, even after the server copy expires. **Remove** starts a standalone question. |
| Dictation | **Dictate** uses in-app `SpeechRecognizer` with partial results when recognition is available, requesting `RECORD_AUDIO` at runtime. Tap **Stop dictating** to cancel. If in-app recognition is unavailable, fails, or microphone permission is denied, the app falls back to the phone's speech recognition app and adds the result to the prompt. Review the prompt before tapping **Send**. |
| Safe wait, pause and cancel | Send a fresh `Idempotency-Key` to `/api/process_query` for each new prompt. Keep the submitted text and key until the API acknowledges it. After acknowledgement, **Stop waiting** pauses the phone’s wait and keeps the request ID. **Check for reply** fetches the saved ID, including after an app restart. Sending a new question replaces the paused request. **Cancel request** (when the server advertises `request_cancel`) calls the server cancel endpoint, handles accepted, already-finished (keeps the reply checkable) and expired responses, and clears the local request when cancelled. After a retryable failure, **Retry** reuses the saved request. Editing the draft offers **Send** and **Retry previous question**. **Ask again** explicitly starts a new request for the same question. |
| Progress | While a request is active, authenticated `GET /api/requests/{id}` supplies the unified stage, queue position/depth, elapsed time, result readiness and TTS status; older servers fall back to the plain stage endpoint. The status line shows useful progress, and polling only runs while waiting with bounded backoff and `Retry-After`, then stops when idle. |
| Errors and offline work | Failures are classified (network, DNS, TLS, auth, queue full, worker offline, rate limited, timeout, server) with distinct hints in status text resources aligned with preflight. **Copy details** copies category, code, HTTP status, retry delay, server and diagnostic details. A connectivity banner shows when offline. Retryable network/service failures queue an automatic retry with exponential backoff; the pending request, attempt counter and idempotency key persist across restarts. |
| Avatar | Reuse the idle, thinking, and talking frames from `bot.tscn`. Animate only while a request is active or speech is playing; idle stays on a single frame. Announce the pet state with a content description. |
| Speech | Ask the server to synthesize the mobile reply when autoplay or **Replay** needs it, then fetch `/api/tts/{unique_id}`. Retry `pending` within a short budget and stop on `failed` or `unavailable`. Cache the latest WAV privately on the phone for Replay. With **Read replies aloud** off, the phone downloads audio only when you tap **Replay**. Later replays use the cached WAV. Replay can download a fresh copy after a file or decoding error. If generation failed and the server is cooling down, wait 15 seconds before trying again. **Stop audio** cancels pending playback or stops a reply already playing. Framework playback controls add play/pause, a seek bar with elapsed/total time, and speed cycling (1.0×/1.25×/1.5×/2.0×). Playback pauses on audio-focus loss transiently and resumes on gain, pauses when headphones disconnect (`ACTION_AUDIO_BECOMING_NOISY`), continues through rotation via a retained controller, and keeps playing when the app is backgrounded; finishing the screen releases it. |
| Background completion & notifications | When a saved acknowledged request is active and the app pauses, a `dataSync` foreground service (`ReplyMonitorService`) polls the existing request contract and posts a **Reply ready** notification, then stops. Notifications require `POST_NOTIFICATIONS` on Android 13+ and are requested when a wait starts; if denied, the service still recovers the reply into local history. Tapping a notification deep-links to the app and opens the saved reply (switching server if needed); opening the app clears waiting/ready notifications and stops monitoring. Polling stops when the request is ready, failed, cancelled or no longer pending. |
| Appearance & local data | **Local data** shows reply/pin/server/audio-cache counts and sizes, cycles **Appearance** (System/Light/Dark; dark palette retained in `values-night` with light defaults and audited contrast), and provides **Export**/**Import** JSON for settings, drafts, pins, histories and cached capabilities via the system document picker (Storage Access Framework). It also clears audio cache, prunes orphaned WAVs, and clears all local data after confirmation. |
| System integrations | Accepts shared text via `ACTION_SEND`/`ACTION_PROCESS_TEXT`, offers static **Dictate** and **Pins** launcher shortcuts plus dynamic pin shortcuts, and registers a **Quick Settings** tile to open dictation. |
| Layout & accessibility | `sw600dp` tablets get a two-pane prompt/answer layout with independent scrolling; dialogs are width-capped on wide screens and the activity keeps `adjustResize` for IME. Avatar state, needs-attention readings and unpin controls have accessibility text/descriptions; the avatar announces state changes; RTL and large-font inflation are covered by tests. |
| App lifecycle | Save draft edits after 300 milliseconds of inactivity and flush the draft on submission, server changes and leaving the screen. Persist prompts and acknowledgements on a background writer before network calls. Preserve the current draft and request identifiers across rotation and return to the app. Resume fetching an acknowledged reply on return. Limit submission retries to the service's one-hour key window. |

## Deferred client work

The following roadmap items remain out of scope for this client wave:

- **A2 · Threads / multi-turn timeline:** the app still sends its per-server `session_id` and stores a flat 20-entry history; a real thread/timeline contract needs API and worker support.
- **A14 · Image/media input and output:** attachment upload and image-reply rendering need an API attachment contract.
- **QR scanning** for server setup.
- **A11 media notification / Media3:** controls, focus/noisy handling, rotation/background playback and replay are implemented with framework `MediaPlayer`; no Media3 dependency or media-style notification was added.
- **A16 Activity Result API:** in-app `SpeechRecognizer` and runtime microphone permission are implemented, but the platform `startActivityForResult`/`onActivityResult` path remains because adding AndroidX Activity is outside the offline dependency policy.
- **A18 landscape phones:** `sw600dp` uses a two-pane layout and dialogs are width-capped; a distinct landscape-phone two-pane variant is not provided (landscape uses wider gutters).
- **A21 AndroidX/Material3/Compose/ViewModel:** no new dependencies were added. Framework-level improvements are in place: adaptive/round/monochrome launcher icon, Android 12+ splash theme attributes, API 30+ edge-to-edge insets, `enableOnBackInvokedCallback`, and a `DialogFragment` history list. Full AndroidX/Material3 migration remains deferred.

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
