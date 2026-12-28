package com.mcgillij.dorf

import android.content.Context
import java.io.File
import java.util.UUID
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class PetStoreTest {
    private val context: Context get() = RuntimeEnvironment.getApplication()
    private val connection = Server.fromInput("https://dorf.example")
    private val prefs get() = context.getSharedPreferences("dorf", Context.MODE_PRIVATE)

    @Test
    fun `upgrade keeps the server and history and drops obsolete credentials`() {
        prefs.edit().putString("server_url", connection.url)
            .putString("token", "legacy-ciphertext").putString("token_iv", "legacy-iv")
            .putString("answer_id", "legacy").putString("answer_text", "Old reply").commit()
        val store = PetStore(context)
        assertEquals(connection, store.server())
        assertEquals("Old reply", store.answer()?.text)
        assertFalse(prefs.contains("token"))
        assertFalse(prefs.contains("token_iv"))
    }

    @Test
    fun `first launch uses packaged URL and saved URL takes precedence`() {
        val store = PetStore(context)
        val packaged = context.getString(R.string.default_server_url)
        assertEquals(packaged.takeIf { it.isNotBlank() }?.let(Server::fromInput), store.server())
        assertTrue(store.saveServer(connection))
        assertEquals(connection, PetStore(context).server())
    }

    @Test
    fun `server switches keep a separate draft and pending request for each path`() {
        val store = PetStore(context)
        store.saveServer(connection)
        store.draft = "Private"
        store.savePending(PendingRequest(store.draft, "private-key", System.currentTimeMillis(), serverUrl = connection.url))
        store.saveServer(Server.fromInput(connection.url + "/other"))
        assertEquals("", store.draft)
        assertNull(store.pending())
        store.draft = "Other"
        store.saveServer(connection)
        assertEquals("Private", store.draft)
        assertEquals("private-key", store.pending()?.key)
    }

    @Test
    fun `changing the packaged URL hides old work and switching back restores it`() {
        val first = PetStore(context, connection.url + "/")
        val next = Server.fromInput("https://other.example")
        first.draft = "Draft"
        val request = PendingRequest("Private", "key", System.currentTimeMillis(), serverUrl = connection.url)
        assertTrue(first.savePending(request))
        val upgraded = PetStore(context, next.url)
        assertNull(upgraded.pending())
        assertEquals("", upgraded.draft)
        assertFalse(upgraded.savePending(request))
        assertTrue(upgraded.saveServer(connection))
        assertEquals(request, upgraded.pending())
        assertEquals("Draft", upgraded.draft)
    }

    @Test
    fun `legacy unbound requests never resume automatically`() {
        val original = PendingRequest("Private", "old", System.currentTimeMillis())
        prefs.edit().putString("pending", original.encode()).commit()
        val store = PetStore(context)
        assertEquals(false, store.pending()?.resume)
    }

    @Test
    fun `history migrates legacy replies and stays separate for each server`() {
        val store = PetStore(context)
        store.saveServer(connection)
        prefs.edit().putString("answer_id", "legacy").putString("answer_text", "Old reply").commit()
        val legacy = Answer("legacy", "Old reply")
        assertEquals(listOf(legacy), store.recentReplies())
        val other = connection.copy(url = connection.url + "/other")
        store.saveServer(other)
        assertTrue(store.recentReplies().isEmpty())
        val otherAnswer = Answer("other", "Another reply")
        store.saveAnswer(otherAnswer)
        store.saveServer(connection)
        assertEquals(listOf(legacy), store.recentReplies())
        assertTrue(store.clearHistory())
        assertNull(store.answer())
        store.saveServer(other)
        assertEquals(otherAnswer, PetStore(context).answer())
    }

    @Test
    fun `history keeps the newest twenty unique replies without losing a newer draft`() {
        val store = PetStore(context)
        store.draft = "Question"
        val request = PendingRequest("Question", "key", 100, id = "first", serverUrl = store.serverUrl)
        assertTrue(store.savePending(request))
        assertTrue(store.saveAnswer(Answer("first", "First answer", "Question"), request))
        assertEquals("", store.draft)
        store.draft = "Next draft"
        for (i in 1..20) store.saveAnswer(Answer("id-$i", "Answer $i", "Question"))
        store.saveAnswer(Answer("id-10", "Updated answer", "Question"))
        val entries = store.recentReplies()
        assertEquals(20, entries.size)
        assertEquals(20, entries.distinctBy { it.id }.size)
        assertEquals("Updated answer", entries.first().text)
        assertEquals("id-1", entries.last().id)
        assertEquals("Next draft", store.draft)
    }

    @Test
    fun `same server keeps the saved answer and changing servers clears it`() {
        val store = PetStore(context)
        assertTrue(store.saveServer(connection))
        val answer = Answer("request-1", "Hi", "Hello")
        assertTrue(store.saveAnswer(answer))
        val request = PendingRequest("Another question", "request-key", 100, serverUrl = connection.url)
        assertTrue(store.savePending(request))
        assertTrue(store.saveServer(connection))
        assertEquals(answer, store.answer())
        assertEquals(request, store.pending())
        assertTrue(store.saveServer(connection.copy(url = "https://other.example")))
        assertNull(store.answer())
        assertNull(store.pending())
    }

    @Test
    fun `a superseded request cannot replace or clear the active request and draft`() {
        val first = PetStore(context, connection.url)
        val second = PetStore(context, connection.url)
        val old = PendingRequest("Same prompt", "first-key", 100, id = "first-id", serverUrl = connection.url)
        val active = old.copy(key = "second-key", id = "second-id")
        first.draft = old.prompt
        assertTrue(first.savePending(old))
        assertTrue(second.savePending(active))
        assertFalse(first.savePending(old.copy(resume = false), replace = false))
        assertTrue(first.saveAnswer(Answer("first-id", "Old reply", old.prompt), old))
        assertEquals(active, second.pending())
        assertEquals(active.prompt, second.draft)
        assertEquals("Old reply", second.answer()?.text)
    }

    @Test
    fun `memory session ids persist per server and rotate when history is cleared`() {
        val store = PetStore(context)
        store.saveServer(connection)
        val first = store.memorySessionId()
        assertTrue(first.matches(Regex("[A-Za-z0-9_-]{1,128}")))
        assertEquals(32, first.length)
        assertEquals(first, store.memorySessionId())
        assertEquals(first, PetStore(context).memorySessionId())

        val other = connection.copy(url = connection.url + "/other")
        store.saveServer(other)
        val otherSession = store.memorySessionId()
        assertTrue(otherSession.matches(Regex("[A-Za-z0-9_-]{1,128}")))
        assertTrue(otherSession != first)
        store.saveServer(connection)
        assertEquals(first, store.memorySessionId())

        prefs.edit().putString("memory_session:${connection.url}", "bad session!").commit()
        val repaired = PetStore(context).memorySessionId()
        assertTrue(repaired.matches(Regex("[A-Za-z0-9_-]{1,128}")))
        assertTrue(repaired != "bad session!")

        assertTrue(store.clearHistory())
        val rotated = store.memorySessionId()
        assertTrue(rotated.matches(Regex("[A-Za-z0-9_-]{1,128}")))
        assertTrue(rotated != repaired)
        store.saveServer(other)
        assertEquals(otherSession, store.memorySessionId())
    }

    @Test
    fun `saving a reply clears only the matching draft and context`() {
        val first = PetStore(context, connection.url)
        val second = PetStore(context, connection.url)
        val request = PendingRequest("Question", "key", 100, id = "answer", serverUrl = connection.url)
        assertTrue(first.savePending(request))
        first.draft = request.prompt
        val reference = ReplyReference("Another question", "Another answer")
        second.reference = reference
        second.draft = "New draft"
        assertTrue(first.saveAnswer(Answer("answer", "Reply", request.prompt), request))
        assertNull(second.pending())
        assertEquals("New draft", second.draft)
        assertEquals(reference, second.reference)
    }
    @Test
    fun `pins migrate labels to canonical ids and expose localized labels`() {
        val store = PetStore(context)
        store.saveServer(connection)
        prefs.edit().putString("pins:${connection.url}", """["Service health","GPU load"]""").commit()
        assertEquals(listOf("service health", "gpu load"), store.pinnedIds())
        assertEquals(
            listOf(context.getString(R.string.check_service_health), context.getString(R.string.check_gpu_load)),
            store.pinned(),
        )
        store.savePins(listOf("Service health", "gpu load", "When was the backup?"))
        assertEquals(
            listOf("service health", "gpu load", "When was the backup?"),
            PetStore(context).pinnedIds(),
        )
    }

    @Test
    fun `saved servers switch delete per-server data and remove cached audio`() {
        val store = PetStore(context, defaultUrl = "")
        val one = Server.fromInput("https://one.example")
        val two = Server.fromInput("https://two.example")
        assertTrue(store.saveServer(one))
        assertTrue(store.saveServer(two))
        assertEquals(listOf(two.url, one.url), store.savedServers())
        assertTrue(store.saveServer(one))
        store.draft = "One draft"
        assertTrue(store.saveAnswer(Answer("one-answer", "One")))
        val cacheFile = File(
            context.cacheDir,
            "dorf-${UUID.nameUUIDFromBytes(one.url.toByteArray())}-one-answer.wav",
        )
        cacheFile.writeText("wav")
        assertEquals(listOf(one.url, two.url), store.savedServers())

        assertTrue(store.removeServer(one.url))
        assertEquals(two.url, store.serverUrl)
        assertEquals(listOf(two.url), store.savedServers())
        assertEquals("", store.draft)
        assertNull(store.answer())
        assertFalse(cacheFile.exists())
    }

    @Test
    fun `pending auto retry fields persist and legacy records default off`() {
        val pending = PendingRequest(
            "Question", "key", System.currentTimeMillis(), id = "request-1",
            resume = false, autoRetry = true, retryAttempt = 3, serverUrl = connection.url,
        )
        assertEquals(pending, PendingRequest.decode(pending.encode()))
        val legacy = JSONObject(pending.encode()).apply {
            remove("auto_retry")
            remove("retry_attempt")
        }.toString()
        val decoded = PendingRequest.decode(legacy)
        assertFalse(decoded.autoRetry)
        assertEquals(0, decoded.retryAttempt)
    }

    @Test
    fun `delete reply prunes only its cached audio and clear history rotates the session`() {
        val store = PetStore(context)
        store.saveServer(connection)
        store.saveAnswer(Answer("keep", "Keep me", "Question"))
        store.saveAnswer(Answer("drop", "Drop me", "Question"))
        val prefix = "dorf-${UUID.nameUUIDFromBytes(connection.url.toByteArray())}-"
        val keep = File(context.cacheDir, "${prefix}keep.wav").apply { writeText("wav") }
        val drop = File(context.cacheDir, "${prefix}drop.wav").apply { writeText("wav") }
        assertTrue(store.deleteReply("drop"))
        assertTrue(keep.exists())
        assertFalse(drop.exists())
        assertEquals(listOf("keep"), store.recentReplies().map { it.id })
        val session = store.memorySessionId()
        assertTrue(store.clearHistory())
        assertTrue(store.recentReplies().isEmpty())
        assertFalse(keep.exists())
        assertTrue(store.memorySessionId() != session)
    }

    @Test
    fun `saved answers keep links and timestamps and trim orphaned audio`() {
        val store = PetStore(context)
        store.saveServer(connection)
        val answer = Answer(
            "linked", "Reply", "Question", links = listOf("https://example.com/source"), savedAt = 123456L,
        )
        assertTrue(store.saveAnswer(answer))
        assertEquals(answer, PetStore(context).answer())
        val prefix = "dorf-${UUID.nameUUIDFromBytes(connection.url.toByteArray())}-"
        val orphan = File(context.cacheDir, "${prefix}orphan.wav")
        orphan.writeText("wav")
        for (i in 1..20) store.saveAnswer(Answer("id-$i", "Answer $i"))
        assertFalse(orphan.exists())
        assertEquals(20, store.recentReplies().size)
    }

}
