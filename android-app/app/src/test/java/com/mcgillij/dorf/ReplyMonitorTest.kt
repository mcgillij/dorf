package com.mcgillij.dorf

import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class ReplyMonitorTest {
    private val context: Context get() = RuntimeEnvironment.getApplication()

    @Test
    fun `reply notifier creates channels posts deep link and clears on open`() {
        val manager = context.getSystemService(NotificationManager::class.java)
        ReplyNotifier.ensureChannels(context)
        val channels = shadowOf(manager).notificationChannels
        assertTrue(channels.any { it.id == ReplyNotifier.CHANNEL_REPLY })
        assertTrue(channels.any { it.id == ReplyNotifier.CHANNEL_WAITING })

        val waiting = ReplyNotifier.waitingNotification(context, "My question")
        assertEquals("My question", waiting.extras.getString(Notification.EXTRA_TEXT))
        assertTrue((waiting.flags and Notification.FLAG_ONGOING_EVENT) != 0)

        val answer = Answer("reply-1", "The answer is ready", "My question")
        val reply = ReplyNotifier.replyNotification(context, answer, "https://dorf.example")
        assertEquals(context.getString(R.string.notification_reply_title), reply.extras.getString(Notification.EXTRA_TITLE))
        assertEquals("The answer is ready", reply.extras.getString(Notification.EXTRA_TEXT))
        val deepLink = shadowOf(reply.contentIntent).savedIntent
        assertEquals(MainActivity.ACTION_OPEN_REPLY, deepLink.action)
        assertEquals("https://dorf.example", deepLink.getStringExtra(MainActivity.EXTRA_SERVER_URL))
        assertEquals("reply-1", deepLink.getStringExtra(MainActivity.EXTRA_REPLY_ID))

        ReplyNotifier.notifyReply(context, answer, "https://dorf.example")
        assertTrue(shadowOf(manager).activeNotifications.any { it.id == ReplyNotifier.NOTIFICATION_REPLY })
        ReplyNotifier.cancelAll(context)
        assertTrue(shadowOf(manager).activeNotifications.isEmpty())
    }

    @Test
    fun `background poller waits on unified state then saves and returns ready`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            store.saveCapabilities(endpoint.url, ServerCapabilities(unifiedStages = true))
            val request = PendingRequest(
                "Question", "monitor-key", System.currentTimeMillis(), id = "req-1",
                serverUrl = endpoint.url,
            )
            assertTrue(store.savePending(request))
            api.enqueue(MockResponse().setBody("""{"request_id":"req-1","stage":"queued"}"""))
            api.enqueue(MockResponse().setBody("""{"request_id":"req-1","stage":"ready","result_ready":true}"""))
            api.enqueue(MockResponse().setBody("""{"response":"Finished in background"}"""))

            assertEquals(
                BackgroundPollResult.Waiting,
                BackgroundReplyPoller.pollOnce(context, endpoint.url, request.key, ApiCall()),
            )
            val ready = BackgroundReplyPoller.pollOnce(context, endpoint.url, request.key, ApiCall())
            assertTrue(ready is BackgroundPollResult.Ready)
            val answer = (ready as BackgroundPollResult.Ready).answer
            assertEquals("Finished in background", answer.text)
            assertEquals("Question", answer.prompt)
            assertNotNull(answer.savedAt.takeIf { it > 0 })
            val saved = PetStore(context).answer()
            assertEquals("Finished in background", saved?.text)
            assertNull(PetStore(context).pending())
            val paths = List(3) { api.takeRequest(1, java.util.concurrent.TimeUnit.SECONDS)!!.path }
            assertEquals(listOf("/api/requests/req-1", "/api/requests/req-1", "/api/fetch_response"), paths)
        }
    }

    @Test
    fun `background poller falls back to answer endpoint for older servers`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            val request = PendingRequest(
                "Legacy question", "legacy-key", System.currentTimeMillis(), id = "legacy-1",
                serverUrl = endpoint.url,
            )
            assertTrue(store.savePending(request))
            api.enqueue(MockResponse().setBody("""{"response":"Legacy answer"}"""))
            val result = BackgroundReplyPoller.pollOnce(context, endpoint.url, request.key, ApiCall())
            assertTrue("result=$result", result is BackgroundPollResult.Ready)
            assertEquals("Legacy answer", PetStore(context).answer()?.text)
            assertTrue(PetStore(context).pending() == null)
            assertEquals("/api/fetch_response", api.takeRequest(1, java.util.concurrent.TimeUnit.SECONDS)!!.path)
        }
    }

    @Test
    fun `background poller ignores stopped or mismatched requests`() {
        val endpoint = Server("https://monitor.example")
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(endpoint))
        val request = PendingRequest(
            "Question", "key", System.currentTimeMillis(), id = "req-2",
            resume = false, serverUrl = endpoint.url,
        )
        assertTrue(store.savePending(request))
        assertEquals(
            BackgroundPollResult.NoPending,
            BackgroundReplyPoller.pollOnce(context, endpoint.url, "key", ApiCall()),
        )
        assertFalse(store.answer() != null)
    }
    @Test
    fun `background poller handles a queued outbox item without losing earlier work`() {
        MockWebServer().use { api ->
            val endpoint = Server(api.url("/").toString().trimEnd('/'))
            val store = PetStore(context, defaultUrl = "")
            assertTrue(store.saveServer(endpoint))
            val now = System.currentTimeMillis()
            val first = PendingRequest(
                "First", "monitor-1", now, id = "req-1", serverUrl = endpoint.url,
            )
            val second = PendingRequest(
                "Second", "monitor-2", now, id = "req-2", serverUrl = endpoint.url,
            )
            assertTrue(store.savePending(first))
            assertTrue(store.enqueuePending(second))
            api.enqueue(MockResponse().setBody("""{"response":"Second answer"}"""))
            val result = BackgroundReplyPoller.pollOnce(context, endpoint.url, second.key, ApiCall())
            assertTrue("result=$result", result is BackgroundPollResult.Ready)
            assertEquals("Second answer", PetStore(context).answer()?.text)
            assertEquals(listOf("monitor-1"), PetStore(context).outbox().map { it.key })
            assertEquals("/api/fetch_response", api.takeRequest(1, java.util.concurrent.TimeUnit.SECONDS)!!.path)
            assertEquals(first.key, BackgroundReplyPoller.nextResumable(context, endpoint.url)?.key)
        }
    }

    @Test
    fun `background poller next resumable skips paused and expired queue entries`() {
        val endpoint = Server("https://queue-monitor.example")
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(endpoint))
        val now = System.currentTimeMillis()
        assertTrue(store.savePending(PendingRequest("Paused", "paused", now, id = "p1", resume = false, serverUrl = endpoint.url)))
        assertTrue(store.enqueuePending(PendingRequest("Expired", "expired", now - 3_600_001, id = "e1", serverUrl = endpoint.url)))
        assertTrue(store.enqueuePending(PendingRequest("Ready", "ready", now, id = "r1", serverUrl = endpoint.url)))
        assertEquals("ready", BackgroundReplyPoller.nextResumable(context, endpoint.url)?.key)
    }

}
