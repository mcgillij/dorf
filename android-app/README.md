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
downloads against a loopback HTTPS server. Add `--offline` once Gradle has cached
the test and lint dependencies. The preflight CLI has its own loopback tests and
requires Python 3.11 or newer and OpenSSL to run them.

```sh
python3 -m unittest discover -s tests
```

## Private connection

Use the existing Tailscale app on the phone. The server daemon is running and has a Tailscale DNS name. At planning time, it had no Serve listeners configured. Keep FastAPI on `127.0.0.1:8100` and use Tailscale Serve as the private HTTPS reverse proxy. Confirm that the phone is on the same tailnet, review the access policy for this host, and enable tailnet HTTPS if needed. [Tailscale on Android](https://tailscale.com/docs/install/android) · [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)

Proposed server setup after checking the access policy:

```sh
tailscale serve status
tailscale serve --bg --https=443 http://127.0.0.1:8100
```

Configure `DORF_API_TOKEN` and restart the API with the current code before enabling Serve. The desktop pet also uses this token when connecting to the same API instance. Use the HTTPS URL printed by Serve and the API token in the app’s **Connection** settings. **Test & save** checks `GET /api/pet/status` for authentication and Redis readiness. The app encrypts the saved token with a key in Android Keystore and uses standard HTTPS certificate verification. [Android Keystore](https://developer.android.com/privacy-and-security/keystore)

Once Serve is configured, run the preflight from `android-app/` on a machine
connected to the tailnet. Use the URL from `tailscale serve status` on the server.

```sh
python3 preflight.py https://your-host.your-tailnet.ts.net
```

Enter the API token at the hidden prompt, or supply it in the `DORF_API_TOKEN`
environment variable for a noninteractive run. The check sends a single HTTPS
`GET /api/pet/status`. It verifies the certificate, checks authentication, and
reports whether the API can reach Redis. It leaves the Serve configuration and
request queue untouched.

To prefill the URL in a local debug APK, create the Git-ignored file
`app/src/debug/res/values/dorf_local_config.xml` under `android-app/`. Use your
Serve URL as the `default_server_url` value.

```xml
<resources>
    <string name="default_server_url" translatable="false">https://your-host.your-tailnet.ts.net</string>
</resources>
```

Paste the token into **Connection** and tap **Test & save**. The dialog stays
open when you switch to another app. If Android recreates Dorf, the dialog
reopens and you can paste the token again.

## Pet behavior

| Feature | Android behavior |
| --- | --- |
| Prompt and answer | Keep the draft visible, show sending and waiting states, and keep the last answer readable. Show connection and authentication errors in the app. |
| Dictation | **Dictate** opens the phone's speech recognition app and adds the result to the prompt. Review the prompt before tapping **Send**. |
| Safe retry | Send a fresh `Idempotency-Key` to `/api/process_query` for each new prompt. Keep the submitted text and key until the API acknowledges it. Once the app has a `unique_id`, Retry calls `/api/fetch_response` with that ID. Ask again creates a new request. Allow the API's default 125-second wait for a reply. |
| Avatar | Reuse the idle, thinking, and talking frames from `bot.tscn`. Poll `/api/avatar_state` while the app is visible. Use local request and playback state to animate the phone pet. |
| Speech | Fetch `/api/tts/{unique_id}` on the existing audio path. Retry `pending` within a short budget and stop on `failed` or `unavailable`. Cache the latest WAV privately on the phone for Replay. Stop and Mute also suppress pending autoplay. Release the player when the app goes to the background. |
| App lifecycle | Preserve the current draft and request identifiers across rotation and return to the app. Resume fetching an acknowledged reply on return. Limit submission retries to the service's one-hour key window. |

## Phone acceptance checks

1. Verify `/api/health` through the Serve URL from the phone on Wi-Fi and cellular data with Tailscale connected. Check that the URL is unreachable when Tailscale is off.
2. Install the debug APK, send a prompt, and verify the answer and WAV playback over cellular data. Confirm that an invalid token produces an authentication error.
3. Verify that the avatar animates, Mute and Stop suppress a delayed WAV, and Replay uses the latest downloaded answer.
4. Drop a submission acknowledgement and verify that Retry recovers the original request. Rotate the phone and background the app during a reply. Confirm that returning recovers the text and that avatar polling and audio playback stop while the app is in the background.
5. Open **Connection**, switch to a password manager, and return. Confirm that the dialog stays open, the URL is still filled in, and the token can be pasted. Tap **Dictate** and confirm that it adds speech to the prompt without sending it.
