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
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import org.junit.Assert.assertEquals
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
}
