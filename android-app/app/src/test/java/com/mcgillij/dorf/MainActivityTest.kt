package com.mcgillij.dorf

import android.app.AlertDialog
import android.content.Context
import android.content.ClipboardManager
import android.os.Looper
import android.widget.Switch
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.robolectric.Shadows.shadowOf
import org.robolectric.util.ReflectionHelpers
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
        store.savePending(PendingRequest(store.draft, "key", System.currentTimeMillis(), resume = false))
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
        val store = PetStore(RuntimeEnvironment.getApplication())
        store.muted = true
        MockWebServer().use { api ->
            api.enqueue(MockResponse().setBody("""{"unique_id":"ack"}"""))
            api.enqueue(MockResponse().setHeadersDelay(1, TimeUnit.SECONDS).setBody("""{"response":"Old wait"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Recovered"}"""))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                val endpoint = Server(api.url("/").toString().trimEnd('/'))
                ReflectionHelpers.setField(activity, "server", endpoint)
                activity.findViewById<EditText>(R.id.prompt).setText("First")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { api.requestCount == 2 && store.pending()?.id == "ack" }
                activity.findViewById<Button>(R.id.stop_waiting).performClick()
                assertEquals(false, store.pending()?.resume)
                controller.recreate()
                val reopened = controller.get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(reopened, "server", endpoint)
                reopened.findViewById<EditText>(R.id.prompt).setText("New draft")
                val check = reopened.findViewById<Button>(R.id.retry)
                assertEquals(reopened.getString(R.string.check_reply), check.text)
                check.performClick()
                awaitUi { store.answer()?.text == "Recovered" }
                assertEquals("New draft", reopened.findViewById<EditText>(R.id.prompt).text.toString())
                assertEquals("New draft", store.draft)
                assertEquals(listOf("/api/process_query", "/api/fetch_response", "/api/fetch_response"),
                    List(3) { api.takeRequest(1, TimeUnit.SECONDS)?.path })
            }
        }
    }

    @Test
    fun `muted reply clears the submitted draft and fetches speech only on first replay`() {
        val store = PetStore(RuntimeEnvironment.getApplication())
        MockWebServer().use { api ->
            api.enqueue(MockResponse().setBody("""{"unique_id":"quiet"}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Text answer","speech_on_demand":true}"""))
            api.enqueue(MockResponse().setResponseCode(202).setBody("""{"status":"accepted"}"""))
            val wav = ByteArray(48)
            "RIFF".toByteArray().copyInto(wav)
            wav[4] = 40
            "WAVE".toByteArray().copyInto(wav, 8)
            api.enqueue(MockResponse().setBody(Buffer().write(wav)))
            Robolectric.buildActivity(MainActivity::class.java).use { controller ->
                val activity = controller.setup().get()
                shadowOf(Looper.getMainLooper()).idle()
                ReflectionHelpers.setField(activity, "server", Server(api.url("/").toString().trimEnd('/')))
                activity.findViewById<Switch>(R.id.read_aloud).isChecked = false
                val input = activity.findViewById<EditText>(R.id.prompt)
                input.setText("Question")
                activity.findViewById<Button>(R.id.send).performClick()
                awaitUi { store.answer()?.id == "quiet" }
                assertEquals("", input.text.toString())
                assertEquals(2, api.requestCount)
                val replay = activity.findViewById<Button>(R.id.replay)
                assertTrue(replay.isEnabled)
                replay.performClick()
                awaitUi { activity.cacheDir.resolve("dorf-quiet.wav").isFile && replay.isEnabled }
                replay.performClick()
                assertEquals(4, api.requestCount)
                val requests = List(4) { api.takeRequest(1, TimeUnit.SECONDS)!! }
                assertEquals("POST", requests[2].method)
                assertEquals("/api/pet/requests/quiet/speech", requests[2].path)
                assertEquals("/api/tts/quiet", requests[3].path)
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
