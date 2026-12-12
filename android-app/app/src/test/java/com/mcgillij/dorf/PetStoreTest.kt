package com.mcgillij.dorf

import android.content.Context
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
        store.saveAnswer(Answer("first", "First answer", "Question"))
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
}
