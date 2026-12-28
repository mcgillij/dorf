package com.mcgillij.dorf

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.ClipboardManager
import android.content.Intent
import android.os.Looper
import android.media.AudioManager
import android.speech.RecognizerIntent
import android.view.inputmethod.EditorInfo
import android.widget.Switch
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.robolectric.Shadows.shadowOf
import org.robolectric.util.ReflectionHelpers
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.TimeUnit
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowAlertDialog

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class MainActivityTest {
    @org.junit.Before
    fun isolateFromLocalBuildServer() {
        val context: Context = RuntimeEnvironment.getApplication()
        context.getSharedPreferences("dorf", Context.MODE_PRIVATE).edit().putString("server_url", "").commit()
    }

    @Test
    fun `save a connection with just its URL`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            activity.findViewById<Button>(R.id.settings).performClick()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            dialog.findViewById<EditText>(R.id.url).setText("https://dorf.example/dorf")
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).performClick()
            assertEquals("https://dorf.example/dorf", PetStore(activity).server()?.url)
        }
    }

    @Test
    fun `a retryable question has one retry action even after editing the draft`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        store.draft = "Original"
        store.savePending(PendingRequest(store.draft, "key", System.currentTimeMillis(), resume = false, serverUrl = store.serverUrl))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val send = activity.findViewById<Button>(R.id.send)
            val retry = activity.findViewById<Button>(R.id.retry)
            assertEquals(activity.getString(R.string.retry), send.text)
            assertEquals(activity.getString(R.string.ask_again), retry.text)
            activity.findViewById<EditText>(R.id.prompt).setText("New question")
            assertEquals(activity.getString(R.string.send), send.text)
            assertEquals(View.VISIBLE, retry.visibility)
            assertEquals(activity.getString(R.string.retry_previous), retry.text)
        }
    }

    @Test
    fun `history and follow up stay on the open screen's server when another window changes the connection`() {
        val first = PetStore(RuntimeEnvironment.getApplication())
        first.saveServer(Server.fromInput("https://first.example"))
        first.saveAnswer(Answer("same-id", "First private reply", "First question"))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val other = PetStore(activity)
            other.saveServer(Server.fromInput("https://second.example"))
            other.saveAnswer(Answer("same-id", "Second private reply", "Second question"))

            activity.findViewById<Button>(R.id.history).performClick()
            val main = shadowOf(Looper.getMainLooper())
            main.idle()
            val list = ShadowAlertDialog.getLatestAlertDialog()
            assertEquals("First question", (list.listView.adapter.getItem(0) as Answer).prompt)
            list.listView.performItemClick(null, 0, 0)
            main.idle()
            ShadowAlertDialog.getLatestAlertDialog().getButton(AlertDialog.BUTTON_NEUTRAL).performClick()
            main.idle()
            assertEquals("First private reply", first.reference?.answer)
            assertEquals(null, other.reference)
        }
    }

    @Test
    fun `history lets the user copy an older reply offline and clear the current server`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        store.saveAnswer(Answer("first", "First reply", "First question"))
        store.saveAnswer(Answer("second", "Second reply", "Second question"))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            activity.findViewById<Button>(R.id.history).performClick()
            val main = shadowOf(Looper.getMainLooper())
            main.idle()
            val list = ShadowAlertDialog.getLatestAlertDialog()
            assertEquals("First question", (list.listView.adapter.getItem(1) as Answer).prompt)
            list.listView.performItemClick(null, 1, 1)
            main.idle()
            val detail = ShadowAlertDialog.getLatestAlertDialog()
            detail.getButton(AlertDialog.BUTTON_POSITIVE).performClick()
            main.idle()
            val clipboard = activity.getSystemService(ClipboardManager::class.java)
            assertEquals("First reply", clipboard.primaryClip!!.getItemAt(0).text)
            assertTrue(list.isShowing)
            list.getButton(AlertDialog.BUTTON_NEUTRAL).performClick()
            main.idle()
            ShadowAlertDialog.getLatestAlertDialog().getButton(AlertDialog.BUTTON_POSITIVE).performClick()
            main.idle()
            assertTrue(store.recentReplies().isEmpty())
            assertEquals(View.GONE, activity.findViewById<View>(R.id.answer_panel).visibility)
        }
    }

    @Test
    fun `pause checks the acknowledged id and keeps a draft typed during the wait`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"ack"}"""))
            api.enqueue(MockResponse().setHeadersDelay(1, TimeUnit.SECONDS).setBody("""{"response":"Old wait"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Recovered"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.findViewById<EditText>(R.id.prompt).setText("First")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { api.requestCount == 2 && store.pending()?.id == "ack" }
                activity.findViewById<Button>(R.id.stop_waiting).performClick()
                awaitUi { store.pending()?.resume == false && activity.findViewById<Button>(R.id.retry).isShown }
                controller.recreate()
                val reopened = controller.get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(reopened, "server", endpoint)
                reopened.findViewById<EditText>(R.id.prompt).setText("New draft")
                val check = reopened.findViewById<Button>(R.id.retry)
                assertEquals(reopened.getString(R.string.check_reply), check.text)
                check.performClick()
                awaitUi { reopened.findViewById<TextView>(R.id.answer).text.toString() == "Recovered" }
                assertEquals("New draft", reopened.findViewById<EditText>(R.id.prompt).text.toString())
                assertEquals("New draft", store.draft)
                assertEquals(listOf("/api/process_query", "/api/fetch_response", "/api/fetch_response"),
                    List(3) { api.takeRequest(1, TimeUnit.SECONDS)?.path })
            }
        }
    }

    @Test
    fun `muted reply clears the submitted draft and fetches speech only on first replay`() {
        MockWebServer().use { api ->
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(Server(api.url("/").toString().trimEnd('/')))
            api.enqueue(MockResponse().setBody("""{"unique_id":"quiet"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Text answer","speech_on_demand":true}"""))
            api.enqueue(MockResponse().setResponseCode(202).setBody("""{"status":"accepted"}"""))
            val broken = ByteArray(48)
            "RIFF".toByteArray().copyInto(broken)
            broken[4] = 40
            "WAVE".toByteArray().copyInto(broken, 8)
            api.enqueue(MockResponse().setBody(Buffer().write(broken)))
            api.enqueue(MockResponse().setResponseCode(202).setBody("""{"status":"accepted"}"""))
            api.enqueue(MockResponse().setBody(Buffer().write(DorfApiTest.pcmWav())))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", Server(api.url("/").toString().trimEnd('/')))
                activity.findViewById<Switch>(R.id.read_aloud).isChecked = false
                val input = activity.findViewById<EditText>(R.id.prompt)
                input.setText("Question")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { input.text.isEmpty() && store.answer()?.id == "quiet" }
                assertEquals("", input.text.toString())
                assertEquals(2, api.requestCount)
                val replay = activity.findViewById<Button>(R.id.replay)
                assertTrue(replay.isEnabled)
                replay.performClick()
                awaitUi { api.requestCount == 4 && replay.isEnabled }
                fun cached() = activity.cacheDir.listFiles().orEmpty().any { it.name.endsWith("-quiet.wav") }
                assertTrue(!cached())
                shadowOf(activity.getSystemService(AudioManager::class.java))
                    .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_FAILED)
                replay.performClick()
                awaitUi { cached() && replay.isEnabled }
                replay.performClick()
                assertTrue(cached())
                assertEquals(6, api.requestCount)
                val requests = List(6) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                assertEquals("POST", requests[2].method)
                assertEquals("/api/pet/requests/quiet/speech", requests[2].path)
                assertEquals("/api/tts/quiet", requests[3].path)
            }
        }
    }

    @Test
    fun `access denial keeps an acknowledged request available for manual retry`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"keep"}"""))
            api.enqueue(MockResponse().setResponseCode(403))
            api.enqueue(MockResponse().setBody("""{"response":"Recovered"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.findViewById<EditText>(R.id.prompt).setText("Question")
                val send = activity.findViewById<Button>(R.id.send)
                send.performClick()
                awaitUi { store.pending()?.canRetry == true && send.text == activity.getString(R.string.check_reply) }
                assertEquals("keep", store.pending()?.id)
                send.performClick()
                awaitUi { store.answer()?.text == "Recovered" }
                val requests = List(3) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                assertEquals(listOf("/api/process_query", "/api/fetch_response", "/api/fetch_response"), requests.map { it.path })
                assertEquals(requests[1].body.readUtf8(), requests[2].body.readUtf8())
            }
        }
    }

    @Test
    fun `a measured row follows up from local history after restart`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        val reading = ResultRow("Workstation", "43°C", false)
        val result = Answer("old", "One GPU", "GPU load", ResultCard("gpu", 123, listOf(reading)), true)
        store.saveAnswer(result)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            assertEquals(result, store.answer())
            activity.findViewById<View>(R.id.result_label).let { (it.parent.parent as View).performClick() }
            assertEquals(result.reference(reading), store.reference)
            assertTrue(store.reference!!.answer.contains("43°C"))
            controller.recreate()
            val reopened = controller.get()
            assertEquals(View.VISIBLE, reopened.findViewById<View>(R.id.reference_panel).visibility)
            reopened.findViewById<View>(R.id.remove_reference).performClick()
            assertEquals(null, store.reference)
            reopened.togglePin("When was the backup?")
            assertEquals(listOf("Service health", "GPU load", "When was the backup?"), PetStore(context).pinned())
        }
    }

    @Test
    fun `switching connections restores drafts independently across recreation`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        val first = Server.fromInput("https://one.example")
        val second = Server.fromInput("https://two.example")
        store.saveServer(first)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            fun switchTo(server: Server) {
                controller.get().findViewById<Button>(R.id.settings).performClick()
                val dialog = ShadowAlertDialog.getLatestAlertDialog()
                dialog.findViewById<EditText>(R.id.url).setText(server.url)
                dialog.getButton(AlertDialog.BUTTON_POSITIVE).performClick()
                shadowOf(Looper.getMainLooper()).idle()
            }
            controller.setup()
            fun input() = controller.get().findViewById<EditText>(R.id.prompt)
            input().setText("First draft")
            switchTo(second)
            assertEquals("", input().text.toString())
            input().setText("Second draft")
            controller.recreate()
            assertEquals("Second draft", input().text.toString())
            switchTo(first)
            assertEquals("First draft", input().text.toString())
        }
    }

    @Test
    fun `typing coalesces writes and delayed storage blocks submission without blocking edits`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"ack"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Saved"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                ReflectionHelpers.setField(activity, "server", endpoint)
                val input = activity.findViewById<EditText>(R.id.prompt)
                input.setText("First")
                input.append(" question")
                assertEquals("", store.draft)
                val gate = CountDownLatch(1)
                val writer = ReflectionHelpers.getStaticField<ExecutorService>(MainActivity::class.java, "writer")
                writer.execute { gate.await(5, TimeUnit.SECONDS) }
                try {
                    activity.findViewById<Button>(R.id.send).performClick()
                    input.setText("Second draft")
                    assertEquals("First question", store.draft)
                    assertEquals(0, api.requestCount)
                    assertEquals(null, store.pending())
                } finally {
                    gate.countDown()
                }
                awaitUi { activity.findViewById<TextView>(R.id.answer).text.toString() == "Saved" }
                assertEquals("Second draft", store.draft)
                assertEquals(2, api.requestCount)
            }
        }
    }

    @Test
    fun `unbound retries require confirmation for the current base URL`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        store.saveServer(Server.fromInput("https://new.example/dorf"))
        val request = PendingRequest("Private", "old", System.currentTimeMillis())
        context.getSharedPreferences("dorf", Context.MODE_PRIVATE).edit().putString("pending", request.encode()).commit()
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val retry = activity.findViewById<Button>(R.id.retry)
            assertEquals(View.VISIBLE, retry.visibility)
            retry.performClick()
            val confirm = ShadowAlertDialog.getLatestAlertDialog()
            assertTrue(shadowOf(confirm).message.toString().contains(store.serverUrl))
            confirm.getButton(AlertDialog.BUTTON_NEGATIVE).performClick()
            assertEquals(false, store.pending()?.resume)
        }
    }

    @Test
    fun `prompt counter updates and input is limited to the server maximum`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val input = activity.findViewById<EditText>(R.id.prompt)
            val counter = activity.findViewById<TextView>(R.id.prompt_counter)
            assertEquals(activity.getString(R.string.prompt_counter, 0, 4000), counter.text.toString())
            input.setText("Hello")
            assertEquals(activity.getString(R.string.prompt_counter, 5, 4000), counter.text.toString())
            input.setText("x".repeat(4500))
            assertEquals(4000, input.length())
            assertEquals(activity.getString(R.string.prompt_counter, 4000, 4000), counter.text.toString())
            input.append("more")
            assertEquals(4000, input.length())
        }
    }

    @Test
    fun `clearing the prompt is undoable`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val input = activity.findViewById<EditText>(R.id.prompt)
            val action = activity.findViewById<Button>(R.id.prompt_action)
            assertEquals(activity.getString(R.string.clear_prompt), action.text.toString())
            assertEquals(activity.getString(R.string.clear_prompt_description), action.contentDescription.toString())
            assertTrue(!action.isEnabled)
            input.setText("Keep this")
            assertTrue(action.isEnabled)
            action.performClick()
            assertEquals("", input.text.toString())
            assertEquals(activity.getString(R.string.undo_prompt), action.text.toString())
            assertEquals(activity.getString(R.string.undo_prompt_description), action.contentDescription.toString())
            assertTrue(action.isEnabled)
            action.performClick()
            assertEquals("Keep this", input.text.toString())
            assertEquals(activity.getString(R.string.clear_prompt), action.text.toString())
            assertEquals(activity.getString(R.string.prompt_counter, 9, 4000),
                activity.findViewById<TextView>(R.id.prompt_counter).text.toString())
        }
    }

    @Test
    fun `dictation is limited to the maximum and can be undone`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val input = activity.findViewById<EditText>(R.id.prompt)
            val action = activity.findViewById<Button>(R.id.prompt_action)
            input.setText("a".repeat(3995))
            val result = Intent().putStringArrayListExtra(
                RecognizerIntent.EXTRA_RESULTS, arrayListOf("world")
            )
            val deliver = Activity::class.java.getDeclaredMethod(
                "onActivityResult",
                Int::class.javaPrimitiveType, Int::class.javaPrimitiveType, Intent::class.java,
            )
            deliver.isAccessible = true
            deliver.invoke(activity, 1, Activity.RESULT_OK, result)
            assertEquals(4000, input.length())
            assertEquals("a".repeat(3995) + " worl", input.text.toString())
            assertEquals(activity.getString(R.string.undo_prompt), action.text.toString())
            action.performClick()
            assertEquals("a".repeat(3995), input.text.toString())
        }
    }

    @Test
    fun `new prompts send the server memory session id`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"memory"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Remembered"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.findViewById<EditText>(R.id.prompt).setText("Remember this")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { activity.findViewById<TextView>(R.id.answer).text.toString() == "Remembered" }
                val request = api.takeRequest(1, TimeUnit.SECONDS)!!
                assertEquals("/api/process_query", request.path)
                val body = org.json.JSONObject(request.body.readUtf8())
                assertEquals(store.memorySessionId(), body.getString("session_id"))
                assertEquals("Remember this", body.getString("query"))
            }
        }
    }

    @Test
    fun `ime send action submits when the send action is enabled`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"ime"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Keyboard reply"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                val input = activity.findViewById<EditText>(R.id.prompt)
                val send = activity.findViewById<Button>(R.id.send)
                assertTrue(!send.isEnabled)
                input.onEditorAction(EditorInfo.IME_ACTION_SEND)
                shadowOf(Looper.getMainLooper()).idle()
                assertEquals(0, api.requestCount)
                input.setText("From keyboard")
                assertTrue(send.isEnabled)
                input.onEditorAction(EditorInfo.IME_ACTION_SEND)
                awaitUi { activity.findViewById<TextView>(R.id.answer).text.toString() == "Keyboard reply" }
                val requests = List(2) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                assertEquals(listOf("/api/process_query", "/api/fetch_response"), requests.map { it.path })
                assertTrue(requests[0].body.readUtf8().contains("From keyboard"))
            }
        }
    }


    @Test
    fun `share target and pin shortcut prefill the prompt`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        store.saveServer(Server.fromInput("https://share.example"))
        store.saveCapabilities(store.serverUrl, ServerCapabilities.FALLBACK)
        store.savePins(listOf("Service health", "When was the backup?"))
        val send = Intent(context, MainActivity::class.java)
            .setAction(Intent.ACTION_SEND)
            .setType("text/plain")
            .putExtra(Intent.EXTRA_TEXT, "Shared question")
        Robolectric.buildActivity(MainActivity::class.java, send).use { controller ->
            val activity = controller.setup().get()
            val prompt = activity.findViewById<EditText>(R.id.prompt)
            assertEquals("Shared question", prompt.text.toString())
        }
        val pin = Intent(context, MainActivity::class.java)
            .setAction(MainActivity.ACTION_PIN)
            .putExtra(MainActivity.EXTRA_PIN_ID, "When was the backup?")
        Robolectric.buildActivity(MainActivity::class.java, pin).use { controller ->
            val activity = controller.setup().get()
            assertEquals("When was the backup?", activity.findViewById<EditText>(R.id.prompt).text.toString())
        }
    }

    @Test
    fun `dark appearance applies night palette and persists`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        store.appearance = AppearanceMode.DARK
        store.saveServer(Server.fromInput("https://theme.example"))
        store.saveCapabilities(store.serverUrl, ServerCapabilities.FALLBACK)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val night = activity.resources.configuration.uiMode and
                android.content.res.Configuration.UI_MODE_NIGHT_MASK
            assertEquals(android.content.res.Configuration.UI_MODE_NIGHT_YES, night)
            assertEquals(android.graphics.Color.parseColor("#151B18"), activity.getColor(R.color.canvas))
            assertEquals(AppearanceMode.DARK, PetStore(activity).appearance)
        }
    }

    @Test
    fun `local data dialog shows counts clears cache and starts export`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context, defaultUrl = "")
        val connection = Server.fromInput("https://local-data.example")
        store.saveServer(connection)
        store.saveAnswer(Answer("data-answer", "Saved", "Question"))
        val wav = java.io.File(
            context.cacheDir,
            "dorf-${java.util.UUID.nameUUIDFromBytes(connection.url.toByteArray())}-data-answer.wav",
        ).apply { writeText("wav") }
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            activity.findViewById<Button>(R.id.local_data).performClick()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            val summary = dialog.findViewById<TextView>(R.id.local_data_summary)
            assertTrue(summary.text.toString().contains("1 saved replies"))
            assertTrue(summary.text.toString().contains("1 cached audio files"))
            dialog.findViewById<Button>(R.id.local_data_clear_audio).performClick()
            assertFalse(wav.exists())
            assertTrue(summary.text.toString().contains("0 cached audio files"))
            dialog.findViewById<Button>(R.id.local_data_export).performClick()
            val started = shadowOf(activity).nextStartedActivityForResult
            assertNotNull(started)
            assertEquals(Intent.ACTION_CREATE_DOCUMENT, started.intent.action)
            assertEquals("application/json", started.intent.type)
            dialog.dismiss()
            shadowOf(Looper.getMainLooper()).idle()
            activity.findViewById<Button>(R.id.local_data).performClick()
            val reopen = ShadowAlertDialog.getLatestAlertDialog()
            reopen.findViewById<Button>(R.id.local_data_clear_all).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val confirm = ShadowAlertDialog.getLatestAlertDialog()
            confirm.getButton(AlertDialog.BUTTON_POSITIVE).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val reloaded = PetStore(context, defaultUrl = "")
            assertTrue(reloaded.recentReplies().isEmpty())
            assertNull(reloaded.server())
        }
    }

    @Test
    fun `history supports timestamps search share replay delete and undo`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        val connection = Server.fromInput("https://history.example")
        store.saveServer(connection)
        store.saveCapabilities(connection.url, ServerCapabilities.FALLBACK)
        store.saveAnswer(Answer("first", "First reply", "First question", savedAt = 1_700_000_000_000L))
        store.saveAnswer(Answer("second", "Second reply", "Second question", savedAt = 1_700_000_100_000L))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            activity.findViewById<Button>(R.id.history).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val list = ShadowAlertDialog.getLatestAlertDialog()
            val adapter = list.listView.adapter
            assertEquals(2, adapter.count)
            val row = adapter.getView(1, null, list.listView)
            assertTrue(row.findViewById<TextView>(R.id.history_time).text.toString().contains("Saved"))
            val search = list.findViewById<EditText>(R.id.history_search)
            search.setText("second")
            shadowOf(Looper.getMainLooper()).idle()
            assertEquals(1, adapter.count)
            assertEquals("Second reply", (adapter.getItem(0) as Answer).text)
            search.setText("")
            shadowOf(Looper.getMainLooper()).idle()
            assertEquals(2, adapter.count)
            list.listView.performItemClick(null, 0, 0)
            shadowOf(Looper.getMainLooper()).idle()
            val detail = ShadowAlertDialog.getLatestAlertDialog()
            detail.findViewById<Button>(R.id.history_share).performClick()
            val chooser = shadowOf(activity).nextStartedActivity
            assertEquals(Intent.ACTION_CHOOSER, chooser.action)
            // Delete from the row detail, then undo restores the original order.
            activity.findViewById<Button>(R.id.history).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val listAgain = ShadowAlertDialog.getLatestAlertDialog()
            listAgain.listView.performItemClick(null, 0, 0)
            shadowOf(Looper.getMainLooper()).idle()
            ShadowAlertDialog.getLatestAlertDialog().findViewById<Button>(R.id.history_delete).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            assertEquals(listOf("first"), store.recentReplies().map { it.id })
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.undo_delete).visibility)
            activity.findViewById<Button>(R.id.undo_delete).performClick()
            assertEquals(listOf("second", "first"), store.recentReplies().map { it.id })
            assertEquals(View.GONE, activity.findViewById<View>(R.id.undo_delete).visibility)
        }
    }

    @Test
    fun `dictation falls back to external app and requests microphone for in app`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            activity.canUseInAppDictation = { false }
            activity.findViewById<Button>(R.id.dictate).performClick()
            val external = shadowOf(activity).nextStartedActivityForResult
            assertNotNull(external)
            assertEquals(RecognizerIntent.ACTION_RECOGNIZE_SPEECH, external.intent.action)

            activity.canUseInAppDictation = { true }
            activity.findViewById<Button>(R.id.dictate).performClick()
            val request = shadowOf(activity).lastRequestedPermission
            assertNotNull(request)
            assertTrue(request.requestedPermissions.contains(android.Manifest.permission.RECORD_AUDIO))
        }
    }

    @Test
    fun `starting a wait requests notification permission and backgrounding starts the monitor`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"bg-1"}"""))
            api.enqueue(MockResponse().setHeadersDelay(4, java.util.concurrent.TimeUnit.SECONDS).setBody("""{"response":"late"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.applyCapabilities(ServerCapabilities(unifiedStages = false))
                activity.findViewById<EditText>(R.id.prompt).setText("Background question")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { api.requestCount == 2 && store.pending()?.id == "bg-1" }
                val permission = shadowOf(activity).lastRequestedPermission
                assertNotNull(permission)
                assertTrue(permission.requestedPermissions.contains(android.Manifest.permission.POST_NOTIFICATIONS))
                controller.pause().stop()
                val service = shadowOf(RuntimeEnvironment.getApplication()).nextStartedService
                assertNotNull(service)
                assertEquals(ReplyMonitorService::class.java.name, service.component?.className)
                assertEquals(ReplyMonitorService.ACTION_START, service.action)
            }
        }
    }

    @Test
    fun `avatar and measured rows expose accessible state descriptions`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        val reading = ResultRow("Workstation", "43°C", true)
        store.saveAnswer(Answer("a11y", "GPU hot", "GPU load", ResultCard("gpu", 1, listOf(reading))))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val pet = activity.findViewById<android.widget.ImageView>(R.id.pet)
            assertEquals(activity.getString(R.string.pet_idle), pet.contentDescription.toString())
            val row = activity.findViewById<View>(R.id.result_label).parent.parent as View
            assertTrue(row.contentDescription.toString().contains(activity.getString(R.string.needs_attention)))
            assertTrue(row.contentDescription.toString().contains("Workstation"))
        }
    }


    @Test
    fun `rotation keeps the active playback controller and cached audio`() {
        val context: Context = RuntimeEnvironment.getApplication()
        org.robolectric.shadows.ShadowMediaPlayer.resetStaticState()
        org.robolectric.shadows.ShadowAudioManager.reset()
        org.robolectric.shadows.ShadowMediaPlayer.setMediaInfoProvider {
            org.robolectric.shadows.ShadowMediaPlayer.MediaInfo(10_000, 0)
        }
        try {
            val store = PetStore(context)
            val connection = Server.fromInput("https://rotate.example")
            store.saveServer(connection)
            store.saveCapabilities(connection.url, ServerCapabilities.FALLBACK)
            store.saveAnswer(Answer("rot", "Rotate reply", "Question"))
            val wav = java.io.File(
                context.cacheDir,
                "dorf-${java.util.UUID.nameUUIDFromBytes(connection.url.toByteArray())}-rot.wav",
            ).apply { writeText("wav") }
            shadowOf(context.getSystemService(AudioManager::class.java))
                .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                activity.findViewById<Button>(R.id.replay).performClick()
                shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
                val before = ReflectionHelpers.getField<PetAudio>(activity, "audio")
                assertTrue(before.active)
                controller.recreate()
                val reopened = controller.get()
                shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
                val after = ReflectionHelpers.getField<PetAudio>(reopened, "audio")
                assertTrue(before === after)
                assertTrue(after.active)
                assertTrue(wav.exists())
                after.stop()
            }
        } finally {
            org.robolectric.shadows.ShadowMediaPlayer.setCreateListener(null)
            org.robolectric.shadows.ShadowMediaPlayer.resetStaticState()
            org.robolectric.shadows.ShadowAudioManager.reset()
        }
    }

    private fun awaitUi(ready: () -> Boolean) {
        val main = shadowOf(Looper.getMainLooper())
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5)
        while (System.nanoTime() < deadline) {
            main.idle()
            if (ready()) return
            Thread.sleep(10)
        }
        assertTrue("Timed out waiting for Android UI", ready())
    }

    @Test
    fun `recreating the connection form restores the edited URL`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            controller.setup().get().findViewById<Button>(R.id.settings).performClick()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            dialog.findViewById<EditText>(R.id.url).setText("https://draft.example")
            controller.recreate()
            val restored = ShadowAlertDialog.getLatestAlertDialog()
            assertTrue(restored.isShowing)
            assertEquals("https://draft.example", restored.findViewById<EditText>(R.id.url).text.toString())
        }
    }
    @Test
    fun `answer links render markdown code and open in the browser`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        val connection = Server.fromInput("https://links.example")
        store.saveServer(connection)
        store.saveCapabilities(connection.url, ServerCapabilities.FALLBACK)
        store.saveAnswer(
            Answer(
                "linked-id", "See **bold** and `code` at https://example.com/docs",
                "Question", links = listOf("https://example.com/source"),
            )
        )
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            val answer = activity.findViewById<TextView>(R.id.answer)
            assertEquals("See bold and code at https://example.com/docs", answer.text.toString())
            val copyCode = activity.findViewById<Button>(R.id.copy_code)
            assertEquals(View.VISIBLE, copyCode.visibility)
            copyCode.performClick()
            val clipboard = activity.getSystemService(ClipboardManager::class.java)
            assertEquals("code", clipboard.primaryClip!!.getItemAt(0).text.toString())
            val links = activity.findViewById<LinearLayout>(R.id.answer_links)
            assertEquals(View.VISIBLE, links.visibility)
            assertEquals(2, links.childCount)
            (links.getChildAt(0) as Button).performClick()
            val started = shadowOf(activity).nextStartedActivity
            assertEquals(Intent.ACTION_VIEW, started.action)
            assertEquals("https://example.com/source", started.data.toString())
        }
    }

    @Test
    fun `pins fill the prompt with localized labels and visible unpin controls`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        val connection = Server.fromInput("https://pins.example")
        store.saveServer(connection)
        store.saveCapabilities(connection.url, ServerCapabilities.FALLBACK)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            val input = activity.findViewById<EditText>(R.id.prompt)
            input.setText("Draft")
            val strip = activity.findViewById<View>(R.id.pin_strip)
            assertEquals(View.VISIBLE, strip.visibility)
            val pins = activity.findViewById<LinearLayout>(R.id.pins)
            assertEquals(2, pins.childCount)
            val wrap = pins.getChildAt(0) as ViewGroup
            val pinButton = wrap.getChildAt(0) as Button
            val unpin = wrap.getChildAt(1) as Button
            val serviceLabel = activity.getString(R.string.check_service_health)
            assertEquals(serviceLabel, pinButton.text.toString())
            assertEquals(activity.getString(R.string.unpin_pin_description, serviceLabel), unpin.contentDescription.toString())
            pinButton.performClick()
            assertEquals("Service health", input.text.toString())
            assertNull(store.pending())
            assertEquals(2, pins.childCount)
            unpin.performClick()
            assertEquals(1, pins.childCount)
            assertFalse("service health" in store.pinnedIds())
            val manage = activity.findViewById<Button>(R.id.manage_pins)
            assertEquals(View.VISIBLE, manage.visibility)
            manage.performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            assertTrue(dialog.isShowing)
            dialog.dismiss()
        }
    }

    @Test
    fun `server cancel distinguishes accepted and expired requests`() {
        for (status in listOf(202, 404)) {
            MockWebServer().use { api ->
                val endpoint = Server(api.url("/").toString().trimEnd('/'))
                val store = PetStore(RuntimeEnvironment.getApplication())
                store.saveServer(endpoint)
                store.muted = true
                api.enqueue(MockResponse().setBody("""{"unique_id":"ack"}"""))
                api.enqueue(MockResponse().setHeadersDelay(5, TimeUnit.SECONDS).setBody("""{"response":"late"}"""))
                if (status == 202) {
                    api.enqueue(MockResponse().setResponseCode(202).setBody("""{"request_id":"ack","status":"accepted","stage":"cancelled"}"""))
                } else {
                    api.enqueue(MockResponse().setResponseCode(404).setBody("""{"detail":"Request expired or unknown"}"""))
                }
                Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                    val activity = controller.setup().get()
                    shadowOf(Looper.getMainLooper()).idle()
                    ReflectionHelpers.setField(activity, "server", endpoint)
                    activity.applyCapabilities(ServerCapabilities(requestCancel = true, unifiedStages = false))
                    shadowOf(Looper.getMainLooper()).idle()
                    val input = activity.findViewById<EditText>(R.id.prompt)
                    input.setText("Cancel me")
                    activity.findViewById<Button>(R.id.send).performClick()
                    awaitUi {
                        api.requestCount == 2 && store.pending()?.id == "ack" &&
                            activity.findViewById<Button>(R.id.cancel_request).isShown
                    }
                    assertTrue(activity.findViewById<Button>(R.id.stop_waiting).isShown)
                    activity.findViewById<Button>(R.id.cancel_request).performClick()
                    val expected = activity.getString(
                        if (status == 202) R.string.cancel_request_done else R.string.cancel_request_expired
                    )
                    awaitUi { activity.findViewById<TextView>(R.id.status).text.toString() == expected }
                    assertNull(store.pending())
                    assertEquals("", input.text.toString())
                    val requests = List(3) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                    assertEquals(
                        listOf("/api/process_query", "/api/fetch_response", "/api/pet/requests/ack/cancel"),
                        requests.map { it.path },
                    )
                    assertEquals("POST", requests[2].method)
                }
            }
        }
    }

    @Test
    fun `structured diagnostics are separate from progress and copyable`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(
                MockResponse().setResponseCode(503).setHeader("Retry-After", "5")
                    .setBody("""{"detail":"Request queue is full","code":"queue_full","request_id":"req-1"}""")
            )
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.findViewById<EditText>(R.id.prompt).setText("Hi")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi {
                    activity.findViewById<TextView>(R.id.status).text.toString().contains("queue is full")
                }
                val copy = activity.findViewById<Button>(R.id.copy_status)
                assertEquals(View.VISIBLE, copy.visibility)
                copy.performClick()
                val clipboard = activity.getSystemService(ClipboardManager::class.java)
                val details = clipboard.primaryClip!!.getItemAt(0).text.toString()
                assertTrue(details.contains("category=QUEUE_FULL"))
                assertTrue(details.contains("code=queue_full"))
                assertTrue(details.contains("retry_after_s=5"))
                assertTrue(details.contains("server=${endpoint.url}"))
            }
        }
    }

    @Test
    fun `saved server picker switches servers and paste previews normalized URLs`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        val one = Server.fromInput("https://one.example")
        val two = Server.fromInput("https://two.example")
        store.saveServer(one)
        store.saveCapabilities(one.url, ServerCapabilities.FALLBACK)
        store.saveServer(two)
        store.saveCapabilities(two.url, ServerCapabilities.FALLBACK)
        store.saveServer(one)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            activity.findViewById<Button>(R.id.settings).performClick()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            val url = dialog.findViewById<EditText>(R.id.url)
            val preview = dialog.findViewById<TextView>(R.id.url_preview)
            url.setText("https://draft.example/path/")
            assertEquals(
                activity.getString(R.string.url_preview, "https://draft.example/path"),
                preview.text.toString(),
            )
            val clipboard = activity.getSystemService(ClipboardManager::class.java)
            clipboard.setPrimaryClip(android.content.ClipData.newPlainText("url", "https://pasted.example/dorf"))
            dialog.findViewById<Button>(R.id.paste_url).performClick()
            assertEquals("https://pasted.example/dorf", url.text.toString())
            assertEquals(
                activity.getString(R.string.url_preview, "https://pasted.example/dorf"),
                preview.text.toString(),
            )
            dialog.findViewById<Button>(R.id.saved_servers).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val picker = ShadowAlertDialog.getLatestAlertDialog()
            assertTrue(picker.isShowing)
            picker.listView.performItemClick(null, 1, 1)
            shadowOf(Looper.getMainLooper()).idle()
            assertEquals(two.url, PetStore(activity).serverUrl)
            assertEquals(two.url, ReflectionHelpers.getField<Server>(activity, "server")?.url)
        }
    }

    @Test
    fun `unified progress text includes queue elapsed and speech state`() {
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            val queued = RequestState(
                "id", "queued", queuePosition = 2, queueDepth = 3,
                elapsedSeconds = 1.5, ttsStatus = "tts_queued",
            )
            val label = activity.stageProgressLabel(queued)
            assertTrue(label.contains(activity.getString(R.string.progress_queued, 2, 3)))
            assertTrue(label.contains("1.5s"))
            assertTrue(label.contains(activity.getString(R.string.progress_tts)))
            val working = activity.stageProgressLabel(RequestState("id", "generating", elapsedSeconds = 4.0))
            assertTrue(working.contains("4.0s"))
        }
    }

    @Test
    fun `worker offline diagnostics include structured category and details`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(
                MockResponse().setResponseCode(503).setHeader("Retry-After", "4")
                    .setBody("""{"detail":"Request worker unavailable","code":"worker_offline"}""")
            )
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.findViewById<EditText>(R.id.prompt).setText("Hi")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi {
                    activity.findViewById<TextView>(R.id.status).text.toString().contains("reply worker is offline")
                }
                activity.findViewById<Button>(R.id.copy_status).performClick()
                val clipboard = activity.getSystemService(ClipboardManager::class.java)
                val details = clipboard.primaryClip!!.getItemAt(0).text.toString()
                assertTrue(details.contains("category=WORKER_OFFLINE"))
                assertTrue(details.contains("code=worker_offline"))
                assertTrue(details.contains("http=503"))
                assertTrue(details.contains("retry_after_s=4"))
                assertTrue(details.contains("server=${endpoint.url}"))
            }
        }
    }

    @Test
    fun `about dialog shows local data summary and copies the serve command`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        val connection = Server.fromInput("https://about.example")
        store.saveServer(connection)
        store.saveAnswer(Answer("about-answer", "Saved reply", "Question"))
        val cached = java.io.File(
            context.cacheDir,
            "dorf-${java.util.UUID.nameUUIDFromBytes(connection.url.toByteArray())}-about-answer.wav",
        )
        cached.writeText("wav")
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            activity.findViewById<Button>(R.id.about).performClick()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            val message = shadowOf(dialog).message.toString()
            val command = activity.getString(R.string.serve_command)
            assertTrue(message.contains(command))
            assertTrue(message.contains("1 saved replies"))
            assertTrue(message.contains("2 pinned questions"))
            assertTrue(message.contains("1 cached audio files"))
            dialog.getButton(AlertDialog.BUTTON_NEUTRAL).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val clipboard = activity.getSystemService(ClipboardManager::class.java)
            assertEquals(command, clipboard.primaryClip!!.getItemAt(0).text.toString())
        }
    }

    @Test
    fun `replacing a pin beyond the limit opens the replacement dialog`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        val connection = Server.fromInput("https://pin-limit.example")
        store.saveServer(connection)
        store.saveCapabilities(connection.url, ServerCapabilities.FALLBACK)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            activity.togglePin("When was the backup?")
            assertEquals(3, store.pinnedIds().size)
            val replaced = store.pinnedIds()[1]
            activity.togglePin("Fourth question")
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            assertTrue(dialog.isShowing)
            assertEquals(activity.getString(R.string.replace_pin), shadowOf(dialog).title)
            dialog.listView.performItemClick(null, 1, 1)
            shadowOf(Looper.getMainLooper()).idle()
            val pins = store.pinnedIds()
            assertEquals(3, pins.size)
            assertTrue("Fourth question" in pins)
            assertTrue(replaced !in pins)
        }
    }

    @Test
    fun `deleting and clearing replies updates the screen and removes cached audio`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context)
        val connection = Server.fromInput("https://history-delete.example")
        store.saveServer(connection)
        store.saveAnswer(Answer("first-id", "First", "One"))
        store.saveAnswer(Answer("second-id", "Second", "Two"))
        val prefix = "dorf-${java.util.UUID.nameUUIDFromBytes(connection.url.toByteArray())}-"
        val firstWav = java.io.File(context.cacheDir, "${prefix}first-id.wav").apply { writeText("wav") }
        val secondWav = java.io.File(context.cacheDir, "${prefix}second-id.wav").apply { writeText("wav") }
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            assertTrue(activity.deleteReply("second-id"))
            assertEquals(listOf("first-id"), store.recentReplies().map { it.id })
            assertEquals("First", activity.findViewById<TextView>(R.id.answer).text.toString())
            assertTrue(firstWav.exists())
            assertFalse(secondWav.exists())
            assertTrue(activity.clearReplyHistory())
            assertTrue(store.recentReplies().isEmpty())
            assertEquals(View.GONE, activity.findViewById<View>(R.id.answer_panel).visibility)
            assertFalse(firstWav.exists())
            assertFalse(secondWav.exists())
        }
    }

    @Test
    fun `unified stage polling updates progress from the request state endpoint`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(RuntimeEnvironment.getApplication())
            store.saveServer(endpoint)
            store.muted = true
            api.enqueue(MockResponse().setBody("""{"unique_id":"ack"}"""))
            api.enqueue(MockResponse().setHeadersDelay(4, TimeUnit.SECONDS).setBody("""{"response":"late"}"""))
            api.enqueue(
                MockResponse().setBody(
                    """{"request_id":"ack","stage":"queued","queue_position":1,"queue_depth":2,"elapsed_seconds":3.5,"tts_status":"tts_queued"}"""
                )
            )
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.applyCapabilities(ServerCapabilities(requestCancel = true, unifiedStages = true))
                shadowOf(Looper.getMainLooper()).idle()
                activity.findViewById<EditText>(R.id.prompt).setText("Poll")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { api.requestCount == 2 && store.pending()?.id == "ack" }
                val poll = ReflectionHelpers.getField<Runnable>(activity, "stagePoll")
                activity.runOnUiThread { poll.run() }
                awaitUi {
                    val text = activity.findViewById<TextView>(R.id.status).text.toString()
                    text.contains("position 1 of 2") && text.contains("3.5s") &&
                        text.contains(activity.getString(R.string.progress_tts))
                }
                val paths = List(3) { api.takeRequest(1, TimeUnit.SECONDS)!!.path }
                assertEquals("/api/requests/ack", paths[2])
            }
        }
    }

    @Test
    fun `attached image uploads once and result media renders then handles 404`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val context: Context = RuntimeEnvironment.getApplication()
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            store.saveCapabilities(endpoint.url, ServerCapabilities.FALLBACK)
            store.muted = true
            val attachmentFile = AttachmentProcessor.attachmentFile(context, endpoint.url, "local-a")
            attachmentFile.parentFile?.mkdirs()
            attachmentFile.writeBytes("jpegbytes".toByteArray())
            val draft = PendingAttachment(
                localId = "local-a", fileName = "photo.jpg", mime = "image/jpeg",
                bytes = 9, width = 10, height = 10, path = attachmentFile.absolutePath,
            )
            assertTrue(store.saveDraftAttachments(listOf(draft)))
            api.enqueue(MockResponse().setBody("""{"attachment_id":"att-1","media_id":"media-1","kind":"image","mime":"image/jpeg","bytes":9,"width":10,"height":10,"expires_at":${System.currentTimeMillis() / 1000 + 3600},"url":"/api/media/media-1"}"""))
            api.enqueue(MockResponse().setBody("""{"unique_id":"ack-att"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Image answer","media":[{"id":"media-out","url":"/api/media/media-out","kind":"image","mime":"image/png","bytes":4,"width":2,"height":2}]}"""))
            api.enqueue(MockResponse().setResponseCode(404).setBody("""{"detail":"Not found"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                ReflectionHelpers.setField(activity, "server", endpoint)
                shadowOf(Looper.getMainLooper()).idle()
                assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.attachment_strip).visibility)
                assertEquals(1, activity.findViewById<LinearLayout>(R.id.attachments).childCount)
                activity.findViewById<EditText>(R.id.prompt).setText("Describe this")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi {
                    api.requestCount >= 4 && store.answer()?.id == "ack-att" &&
                        activity.findViewById<TextView>(R.id.answer).text.toString() == "Image answer" &&
                        activity.findViewById<LinearLayout>(R.id.answer_media).childCount == 1
                }
                val mediaView = activity.findViewById<LinearLayout>(R.id.answer_media).getChildAt(0) as ImageView
                awaitUi { mediaView.contentDescription?.toString() == activity.getString(R.string.media_unavailable) }
                val requests = List(4) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                assertEquals(
                    listOf("/api/attachments", "/api/process_query", "/api/fetch_response", "/api/media/media-out"),
                    requests.map { it.path },
                )
                assertEquals("image/jpeg", requests[0].getHeader("Content-Type"))
                assertEquals("photo.jpg", requests[0].getHeader("X-File-Name"))
                assertEquals("jpegbytes", requests[0].body.readUtf8())
                val body = org.json.JSONObject(requests[1].body.readUtf8())
                assertEquals("Describe this", body.getString("query"))
                assertEquals("att-1", body.getJSONArray("attachments").getString(0))
                assertEquals(1, store.answer()?.media?.size)
                assertEquals("media-out", store.answer()?.media?.first()?.id)
                assertEquals(1, store.answer()?.promptAttachmentCount)
                assertTrue(store.outbox().isEmpty())
                assertTrue(store.draftAttachments().isEmpty())
                assertEquals(View.GONE, activity.findViewById<View>(R.id.attachment_strip).visibility)
            }
        }
    }

    @Test
    fun `attachment chips can be previewed removed and camera requests permission`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context, defaultUrl = "")
        val endpoint = Server.fromInput("https://attach-ui.example")
        assertTrue(store.saveServer(endpoint))
        store.saveCapabilities(endpoint.url, ServerCapabilities.FALLBACK)
        val file = AttachmentProcessor.attachmentFile(context, endpoint.url, "local-b")
        file.parentFile?.mkdirs()
        file.writeBytes("image".toByteArray())
        val item = PendingAttachment(
            localId = "local-b", fileName = "shot.jpg", bytes = 5, width = 2, height = 2,
            path = file.absolutePath,
        )
        assertTrue(store.saveDraftAttachments(listOf(item)))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            val chip = activity.findViewById<LinearLayout>(R.id.attachments).getChildAt(0) as ViewGroup
            (chip.getChildAt(0) as ImageView).performClick()
            shadowOf(Looper.getMainLooper()).idle()
            val preview = ShadowAlertDialog.getLatestAlertDialog()
            assertTrue(preview.isShowing)
            preview.dismiss()
            (chip.getChildAt(2) as Button).performClick()
            assertTrue(store.draftAttachments().isEmpty())
            assertTrue(activity.findViewById<View>(R.id.attachment_strip).visibility == View.GONE)
            activity.findViewById<Button>(R.id.attach_image).performClick()
            val picked = shadowOf(activity).nextStartedActivityForResult
            assertNotNull(picked)
            assertTrue(picked.intent.action == Intent.ACTION_OPEN_DOCUMENT || picked.intent.action == Intent.ACTION_GET_CONTENT)
            activity.findViewById<Button>(R.id.camera_image).performClick()
            val permission = shadowOf(activity).lastRequestedPermission
            assertNotNull(permission)
            assertTrue(permission.requestedPermissions.contains(android.Manifest.permission.CAMERA))
        }
    }

    @Test
    fun `conversation threads use per thread sessions render a timeline and follow up`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val context: Context = RuntimeEnvironment.getApplication()
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            store.saveCapabilities(endpoint.url, ServerCapabilities.FALLBACK)
            store.muted = true
            val mainId = store.activeThreadId()
            val mainSession = store.memorySessionId()
            api.enqueue(MockResponse().setBody("""{"unique_id":"t-new"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Answer in new thread"}"""))
            api.enqueue(MockResponse().setBody("""{"unique_id":"t-main"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Answer in main thread"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                ReflectionHelpers.setField(activity, "server", endpoint)
                shadowOf(Looper.getMainLooper()).idle()
                activity.findViewById<Button>(R.id.thread_new).performClick()
                assertEquals(2, store.threads().size)
                val newId = store.activeThreadId()
                val newSession = store.memorySessionId()
                assertTrue(newId != mainId && newSession != mainSession)
                activity.findViewById<EditText>(R.id.prompt).setText("New thread question")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { store.answer()?.id == "t-new" && store.answer()?.text == "Answer in new thread" }
                val first = api.takeRequest(1, TimeUnit.SECONDS)!!
                assertEquals(newSession, org.json.JSONObject(first.body.readUtf8()).getString("session_id"))
                val firstAnswerRequest = api.takeRequest(1, TimeUnit.SECONDS)!!
                assertEquals("/api/fetch_response", firstAnswerRequest.path)
                assertTrue(activity.findViewById<LinearLayout>(R.id.thread_timeline).childCount > 0)
                assertTrue(store.messagesForThread(newId).any { it.text == "Answer in new thread" })

                // Switch back to the original thread from the conversation list.
                activity.findViewById<Button>(R.id.thread_title).performClick()
                shadowOf(Looper.getMainLooper()).idle()
                val picker = ShadowAlertDialog.getLatestAlertDialog()
                val threads = store.threads()
                val mainIndex = threads.indexOfFirst { it.id == mainId }
                picker.listView.performItemClick(null, mainIndex, mainIndex.toLong())
                shadowOf(Looper.getMainLooper()).idle()
                assertEquals(mainId, store.activeThreadId())
                assertEquals(mainSession, store.memorySessionId())
                activity.findViewById<EditText>(R.id.prompt).setText("Main thread question")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { store.answer()?.id == "t-main" }
                val second = api.takeRequest(1, TimeUnit.SECONDS)!!
                assertEquals("/api/process_query", second.path)
                assertEquals(mainSession, org.json.JSONObject(second.body.readUtf8()).getString("session_id"))
                assertEquals("/api/fetch_response", api.takeRequest(1, TimeUnit.SECONDS)!!.path)

                // Follow up on an older turn from the new thread.
                activity.findViewById<Button>(R.id.thread_title).performClick()
                shadowOf(Looper.getMainLooper()).idle()
                val again = ShadowAlertDialog.getLatestAlertDialog()
                val newIndex = store.threads().indexOfFirst { it.id == newId }
                again.listView.performItemClick(null, newIndex, newIndex.toLong())
                shadowOf(Looper.getMainLooper()).idle()
                val timeline = activity.findViewById<LinearLayout>(R.id.thread_timeline)
                val follow = findButton(timeline, activity.getString(R.string.follow_up))
                assertNotNull(follow)
                follow!!.performClick()
                assertEquals("Answer in new thread", store.reference?.answer)
            }
        }
    }

    @Test
    fun `recovered pending request switches to its bound thread`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context, defaultUrl = "")
        val endpoint = Server.fromInput("https://pending-thread.example")
        assertTrue(store.saveServer(endpoint))
        store.saveCapabilities(endpoint.url, ServerCapabilities.FALLBACK)
        val thread = store.createThread("Bound thread")
        store.switchThread(store.threads().first().id)
        val request = PendingRequest(
            "Queued", "bound-key", System.currentTimeMillis(), serverUrl = endpoint.url,
            resume = false, retryable = true, threadId = thread.id, sessionId = thread.sessionId,
        )
        assertTrue(store.savePending(request))
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            assertEquals(thread.id, store.activeThreadId())
            assertEquals(thread.id, ReflectionHelpers.getField<PendingRequest>(activity, "pending")?.threadId)
        }
    }

    @Test
    fun `outbox panel lists queued prompts and supports resume remove and retry`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val context: Context = RuntimeEnvironment.getApplication()
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            store.saveCapabilities(endpoint.url, ServerCapabilities.FALLBACK)
            store.muted = true
            val now = System.currentTimeMillis()
            val first = PendingRequest(
                "First queued", "queue-1", now, id = "qid-1",
                resume = false, retryable = true, serverUrl = endpoint.url,
            )
            val second = PendingRequest(
                "Second queued", "queue-2", now + 1, resume = false, retryable = true,
                serverUrl = endpoint.url,
            )
            assertTrue(store.savePending(first))
            assertTrue(store.enqueuePending(second))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                ReflectionHelpers.setField(activity, "server", endpoint)
                shadowOf(Looper.getMainLooper()).idle()
                val section = activity.findViewById<View>(R.id.outbox_section)
                assertEquals(View.VISIBLE, section.visibility)
                assertTrue(activity.findViewById<TextView>(R.id.outbox_count).text.toString().contains("2"))
                val items = activity.findViewById<LinearLayout>(R.id.outbox_items)
                assertEquals(2, items.childCount)
                val secondRow = items.getChildAt(1) as ViewGroup
                val secondActions = secondRow.getChildAt(2) as ViewGroup
                val resume = findButtonWithText(secondActions, activity.getString(R.string.outbox_resume))
                assertNotNull(resume)
                resume!!.performClick()
                shadowOf(Looper.getMainLooper()).idle()
                assertTrue(store.outbox()[1].resume)
                assertEquals(0, api.requestCount)
                val refreshed = activity.findViewById<LinearLayout>(R.id.outbox_items)
                val pausedSecondActions = (refreshed.getChildAt(1) as ViewGroup).getChildAt(2) as ViewGroup
                val pause = findButtonWithText(pausedSecondActions, activity.getString(R.string.outbox_pause))
                assertNotNull(pause)
                pause!!.performClick()
                shadowOf(Looper.getMainLooper()).idle()
                assertFalse(store.outbox()[1].resume)

                val firstRow = (activity.findViewById<LinearLayout>(R.id.outbox_items)).getChildAt(0) as ViewGroup
                val firstActions = firstRow.getChildAt(2) as ViewGroup
                val remove = findButtonWithText(firstActions, activity.getString(R.string.outbox_remove))
                assertNotNull(remove)
                remove!!.performClick()
                shadowOf(Looper.getMainLooper()).idle()
                assertEquals(listOf("queue-2"), store.outbox().map { it.key })
                assertTrue(activity.findViewById<TextView>(R.id.outbox_count).text.toString().contains("1"))

                api.enqueue(MockResponse().setBody("""{"unique_id":"retry-id"}"""))
                api.enqueue(MockResponse().setBody("""{"response":"Retried answer"}"""))
                val row = activity.findViewById<LinearLayout>(R.id.outbox_items).getChildAt(0) as ViewGroup
                val actions = row.getChildAt(2) as ViewGroup
                val retry = findButtonWithText(actions, activity.getString(R.string.outbox_retry))
                assertNotNull(retry)
                retry!!.performClick()
                awaitUi {
                    store.answer()?.text == "Retried answer" &&
                        activity.findViewById<View>(R.id.outbox_section).visibility == View.GONE
                }
                val request = api.takeRequest(1, TimeUnit.SECONDS)!!
                assertEquals("Second queued", org.json.JSONObject(request.body.readUtf8()).getString("query"))
                assertTrue(store.outbox().isEmpty())
            }
        }
    }

    @Test
    fun `connection scan qr launches scanner and prefills a validated server`() {
        val context: Context = RuntimeEnvironment.getApplication()
        val store = PetStore(context, defaultUrl = "")
        store.saveServer(Server.fromInput("https://existing.example"))
        store.saveCapabilities(store.serverUrl, ServerCapabilities.FALLBACK)
        Robolectric.buildActivity(MainActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            activity.findViewById<Button>(R.id.settings).performClick()
            val dialog = ShadowAlertDialog.getLatestAlertDialog()
            dialog.findViewById<Button>(R.id.scan_qr).performClick()
            val started = shadowOf(activity).nextStartedActivityForResult
            assertNotNull(started)
            assertEquals(QrScannerActivity::class.java.name, started.intent.component?.className)
            activity.handleScannedServer(null, "  <https://scan.example/dorf/>  ")
            assertEquals("https://scan.example/dorf", dialog.findViewById<EditText>(R.id.url).text.toString())
            assertTrue(
                dialog.findViewById<TextView>(R.id.url_preview).text.toString()
                    .contains("https://scan.example/dorf")
            )
            activity.handleScannedServer(null, "http://insecure.example")
            assertEquals("https://scan.example/dorf", dialog.findViewById<EditText>(R.id.url).text.toString())
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).performClick()
            assertTrue(store.savedServers().contains("https://scan.example/dorf"))
        }
    }

    private fun findButton(root: ViewGroup, text: String): Button? {
        for (i in 0 until root.childCount) {
            val child = root.getChildAt(i)
            if (child is Button && child.text.toString() == text && child.visibility == View.VISIBLE) return child
            if (child is ViewGroup) findButton(child, text)?.let { return it }
        }
        return null
    }

    private fun findButtonWithText(root: ViewGroup, text: String): Button? = findButton(root, text)

    @Test
    fun `retrying after submission failure reuses the uploaded attachment id`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val context: Context = RuntimeEnvironment.getApplication()
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            store.saveCapabilities(endpoint.url, ServerCapabilities.FALLBACK)
            store.muted = true
            val attachmentFile = AttachmentProcessor.attachmentFile(context, endpoint.url, "local-retry")
            attachmentFile.parentFile?.mkdirs()
            attachmentFile.writeBytes("jpegbytes".toByteArray())
            val draft = PendingAttachment(
                localId = "local-retry", fileName = "retry.jpg", mime = "image/jpeg",
                bytes = 9, width = 10, height = 10, path = attachmentFile.absolutePath,
            )
            assertTrue(store.saveDraftAttachments(listOf(draft)))
            api.enqueue(MockResponse().setBody("""{"attachment_id":"att-retry","media_id":"media-retry","kind":"image","mime":"image/jpeg","bytes":9,"width":10,"height":10,"expires_at":${System.currentTimeMillis() / 1000 + 3600},"url":"/api/media/media-retry"}"""))
            api.enqueue(MockResponse().setResponseCode(503).setBody("""{"detail":"Queue full","code":"queue_full"}"""))
            api.enqueue(MockResponse().setBody("""{"unique_id":"ack-retry"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Recovered after upload"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                ReflectionHelpers.setField(activity, "server", endpoint)
                shadowOf(Looper.getMainLooper()).idle()
                activity.findViewById<EditText>(R.id.prompt).setText("Retry this image")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { store.pending()?.canRetry == true && store.pending()?.attachmentIds == listOf("att-retry") }
                assertEquals(2, api.requestCount)
                assertEquals("att-retry", store.draftAttachments().first().remoteId)
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { store.answer()?.text == "Recovered after upload" }
                val requests = List(4) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                assertEquals(
                    listOf("/api/attachments", "/api/process_query", "/api/process_query", "/api/fetch_response"),
                    requests.map { it.path },
                )
                for (index in listOf(1, 2)) {
                    val body = org.json.JSONObject(requests[index].body.readUtf8())
                    assertEquals("att-retry", body.getJSONArray("attachments").getString(0))
                }
            }
        }
    }

}
