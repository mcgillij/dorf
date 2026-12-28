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

The JVM tests cover authentication, recovery from saved requests, and WAV
downloads against a loopback HTTPS server. Local Android tests use Robolectric
to exercise URL persistence and migration from token-based connections. Add `--offline` once Gradle has cached
the test and lint dependencies. The preflight CLI has its own loopback tests and
requires Python 3.11 or newer and OpenSSL to run them.

```sh
python3 -m unittest discover -s tests
```

See the [environment reference](../docs/environment.md) for `DORF_API_TOKEN`/server setup, the [runbook](../docs/runbook.md) for troubleshooting, and the [upgrade runbook](../docs/upgrade.md) for APK/server rollout order. CI and tagged releases publish a debug-signed APK; production signing secrets are not yet configured.

## Private connection

Use the existing Tailscale app on the phone. Keep FastAPI on `127.0.0.1:8100` and use Tailscale Serve as the private HTTPS reverse proxy. Confirm that the phone is on the same tailnet, review the access policy for this host, and enable tailnet HTTPS if needed. [Tailscale on Android](https://tailscale.com/docs/install/android) · [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

Mount Dorf at `/dorf` so another service can use the same hostname at `/`.

```sh
tailscale serve status
tailscale serve --bg --https=443 --set-path=/dorf http://127.0.0.1:8100
```

Set `DORF_TAILSCALE_LOGIN` in `api/.env` to your exact Tailscale account login and restart the API. Serve supplies the signed-in user’s identity to the loopback API. Keep `DORF_API_TOKEN` configured for desktop clients that use it. [Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

Sign in to Tailscale on the phone and open Dorf. The private build uses its bundled HTTPS URL on first launch. The full base URL, including the path, identifies the server for drafts, pending work, replies, pins, and cached audio. Changing servers hides the previous server’s work. Switch back to recover it. When an older version saved a draft or request without identifying the server, review the destination before restoring the draft or retrying the request. **Connection** lets you change that URL. **Test** checks account access and reply worker readiness, and **Save** works offline. Upgrades keep the saved URL and remove the old encrypted token.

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
| Prompt and answer | Show the latest reply with its submitted question. When a reply arrives, clear the submitted text if the draft still matches. **Recent replies** stores up to 20 replies per server on this device. Open or copy a reply offline, or use **Clear history** to remove that server’s replies and start a new conversation memory session. Each server keeps its own memory session ID and sends it as `session_id` with `/api/process_query`. |
| Pinned questions | Tap **Service health** or **GPU load** below an empty prompt to run a check. The results show the check time and list unavailable readings first. Pin questions from their replies, up to three per server. Long-press a pin to remove it. |
| Follow-ups | Tap a measurement or **Ask about this** on a current or saved reply. The next question includes a local copy of that reply and its readings, even after the server copy expires. **Remove** starts a standalone question. |
| Dictation | **Dictate** opens the phone's speech recognition app and adds the result to the prompt. Review the prompt before tapping **Send**. |
| Safe retry | Send a fresh `Idempotency-Key` to `/api/process_query` for each new prompt. Keep the submitted text and key until the API acknowledges it. After acknowledgement, **Stop waiting** pauses the phone’s wait. **Check for reply** fetches the saved ID, including after an app restart. Sending a new question replaces the paused request. After a retryable failure, **Retry** reuses the saved request. Editing the draft offers **Send** and **Retry previous question**. **Ask again** explicitly starts a new request for the same question. Allow the API's default 125-second wait for a reply. |
| Avatar | Reuse the idle, thinking, and talking frames from `bot.tscn`. Show progress from the active request while waiting. The talking animation follows audio playing on this phone. |
| Speech | Ask the server to synthesize the mobile reply when autoplay or **Replay** needs it, then fetch `/api/tts/{unique_id}`. Retry `pending` within a short budget and stop on `failed` or `unavailable`. Cache the latest WAV privately on the phone for Replay. With **Read replies aloud** off, the phone downloads audio only when you tap **Replay**. Later replays use the cached WAV. Replay can download a fresh copy after a file or decoding error. If generation failed and the server is cooling down, wait 15 seconds before trying again. **Stop audio** cancels pending playback or stops a reply already playing. Release the player when the app goes to the background. |
| App lifecycle | Save draft edits after 300 milliseconds of inactivity and flush the draft on submission, server changes and leaving the screen. Persist prompts and acknowledgements on a background writer before network calls. Preserve the current draft and request identifiers across rotation and return to the app. Resume fetching an acknowledged reply on return. Limit submission retries to the service's one-hour key window. |

## Phone acceptance checks

1. Verify `/dorf/api/health` on the Serve host from the phone on Wi-Fi and cellular data with Tailscale connected. Check that the URL is unreachable when Tailscale is off.
2. Install the debug APK, send a prompt, and verify the answer and WAV playback over cellular data. Confirm **Connection → Test** succeeds with the allowed Tailscale account.
3. Verify that the avatar animates, turning off **Read replies aloud** and tapping **Stop audio** each suppress a delayed WAV, and Replay uses the latest downloaded answer.
4. Drop a submission acknowledgement and verify that Retry recovers the original request. Rotate the phone and background the app during a reply. Confirm that returning recovers the text and that request polling and audio playback stop while the app is in the background.
5. Rotate with **Connection** open and verify that the edited URL is preserved. Tap **Dictate** and confirm that it adds speech to the prompt without sending it.
6. Save the connection while offline, force-stop Dorf, and reopen it. Confirm the saved URL appears. Reconnect to Tailscale and tap **Test**.
