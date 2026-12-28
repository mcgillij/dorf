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

    @Test
    fun `appearance preference persists and falls back to system`() {
        val store = PetStore(context)
        assertEquals(AppearanceMode.SYSTEM, store.appearance)
        store.appearance = AppearanceMode.DARK
        assertEquals(AppearanceMode.DARK, PetStore(context).appearance)
        store.appearance = AppearanceMode.LIGHT
        assertEquals(AppearanceMode.LIGHT, PetStore(context).appearance)
        prefs.edit().putString(AppearanceMode.KEY, "unknown").commit()
        assertEquals(AppearanceMode.SYSTEM, PetStore(context).appearance)
    }

    @Test
    fun `export and import round trip settings history pins and capabilities`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        store.appearance = AppearanceMode.LIGHT
        store.muted = true
        store.draft = "Saved draft"
        store.savePins(listOf("Service health", "When was the backup?"))
        store.saveCapabilities(connection.url, ServerCapabilities(requestCancel = true, maxPromptChars = 2222))
        val answer = Answer("answer-1", "Saved reply", "Saved question", links = listOf("https://example.com/x"), savedAt = 1234L)
        assertTrue(store.saveAnswer(answer))
        val encoded = store.exportData().toString()

        assertTrue(store.clearAllLocalData())
        assertNull(store.answer())
        store.appearance = AppearanceMode.DARK
        assertTrue(store.importData(encoded))

        val restored = PetStore(context, defaultUrl = "")
        assertEquals(connection, restored.server())
        assertEquals(listOf(connection.url), restored.savedServers())
        assertEquals("Saved draft", restored.draft)
        assertEquals(listOf("service health", "When was the backup?"), restored.pinnedIds())
        assertEquals(listOf(answer), restored.recentReplies())
        assertEquals(AppearanceMode.LIGHT, restored.appearance)
        assertTrue(restored.muted)
        assertTrue(restored.capabilities()?.requestCancel == true)
        assertEquals(2222, restored.capabilities()?.maxPromptChars)
    }

    @Test
    fun `invalid backups are rejected without changing local data`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        store.saveAnswer(Answer("keep", "Keep"))
        assertFalse(store.importData("not json"))
        assertFalse(store.importData("""{"format":"other","version":1,"servers":{}}"""))
        assertFalse(store.importData("""{"format":"dorf-backup","version":9,"servers":{}}"""))
        assertFalse(store.importData("""{"format":"dorf-backup","version":1,"servers":{"https://x.example":"bad"}}"""))
        assertEquals(connection, store.server())
        assertEquals(listOf("keep"), store.recentReplies().map { it.id })
    }

    @Test
    fun `local data tools clear cached audio prune orphans and clear everything`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        store.appearance = AppearanceMode.DARK
        store.draft = "Draft"
        store.savePins(listOf("Service health"))
        store.saveAnswer(Answer("keep", "Keep"))
        val prefix = "dorf-${UUID.nameUUIDFromBytes(connection.url.toByteArray())}-"
        val keep = File(context.cacheDir, "${prefix}keep.wav").apply { writeText("wav") }
        val orphan = File(context.cacheDir, "${prefix}orphan.wav").apply { writeText("wav") }
        val speech = File(context.cacheDir, "speech-stale.tmp").apply { writeText("tmp") }
        assertEquals(1, store.localDataSummary().orphanAudioFiles)
        assertEquals(2, store.pruneOrphanedAudio())
        assertTrue(keep.exists())
        assertFalse(orphan.exists())
        assertFalse(speech.exists())

        assertEquals(1, store.clearAudioCache())
        assertFalse(keep.exists())
        assertEquals(0, store.audioCacheFiles().size)

        keep.writeText("wav")
        assertTrue(store.clearAllLocalData())
        assertNull(store.server())
        assertEquals("", store.draft)
        assertTrue(store.recentReplies().isEmpty())
        assertTrue(store.pinnedIds().isNotEmpty()) // built-in pins fall back after reset
        assertEquals(AppearanceMode.SYSTEM, store.appearance)
        assertFalse(keep.exists())
    }

    @Test
    fun `deleted replies can be restored at their old position`() {
        val store = PetStore(context)
        store.saveServer(connection)
        val first = Answer("first", "First", savedAt = 2L)
        val second = Answer("second", "Second", savedAt = 1L)
        store.saveAnswer(second)
        store.saveAnswer(first)
        assertEquals(listOf("first", "second"), store.recentReplies().map { it.id })
        val removed = store.recentReplies()[1]
        assertTrue(store.deleteReply(removed.id))
        assertEquals(listOf("first"), store.recentReplies().map { it.id })
        assertTrue(store.restoreReply(removed, 1))
        assertEquals(listOf("first", "second"), store.recentReplies().map { it.id })
    }

    @Test
    fun `threads migrate legacy replies keep sessions isolated and persist`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        prefs.edit().putString(
            "reply_history:${connection.url}",
            """[{"id":"legacy","text":"Old reply","prompt":"Old question","saved_at":10}]""",
        ).commit()
        val fresh = PetStore(context, defaultUrl = "")
        assertEquals(1, fresh.threads().size)
        val mainId = fresh.activeThreadId()
        val mainSession = fresh.memorySessionId()
        assertTrue(mainSession.matches(DorfApi.SESSION_ID))
        assertEquals(listOf("legacy"), fresh.messagesForThread().map { it.id })

        val second = fresh.createThread("Evening chat")
        assertTrue(second.sessionId.matches(DorfApi.SESSION_ID))
        assertTrue(second.sessionId != mainSession)
        assertEquals(second.id, fresh.activeThreadId())
        assertTrue(fresh.saveAnswer(Answer("new", "New reply", "New question", savedAt = 20)))
        val reopened = PetStore(context, defaultUrl = "")
        assertEquals(second.id, reopened.activeThreadId())
        assertEquals(second.id, reopened.answer()?.threadId)
        assertEquals(listOf("new"), reopened.messagesForThread().map { it.id })
        assertEquals(listOf("legacy"), reopened.messagesForThread(mainId).map { it.id })

        assertTrue(reopened.switchThread(mainId))
        assertEquals(mainSession, reopened.memorySessionId())
        assertTrue(reopened.renameThread(second.id, "Renamed chat"))
        assertTrue(reopened.threads().first { it.id == second.id }.title == "Renamed chat")
        val request = PendingRequest(
            "Follow up", "thread-key", 30L, serverUrl = connection.url,
            threadId = second.id, sessionId = second.sessionId,
        )
        assertTrue(reopened.savePending(request))
        assertEquals(request, PetStore(context, defaultUrl = "").pending())
        assertEquals(listOf(mainId, second.id), PetStore(context, defaultUrl = "").threads().map { it.id }.filter { it in setOf(second.id, mainId) })
        assertTrue(reopened.deleteThread(second.id))
        assertTrue(reopened.recentReplies().none { it.id == "new" })
        assertEquals(listOf("legacy"), reopened.recentReplies().map { it.id })
        assertEquals(mainId, reopened.activeThreadId())
        assertEquals(mainSession, reopened.memorySessionId())
    }

    @Test
    fun `deleting the last thread recreates a default and export import keeps threads`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        val original = store.memorySessionId()
        val second = store.createThread("Saved thread")
        assertTrue(store.saveAnswer(Answer("saved", "Saved reply", "Saved prompt")))
        val exported = store.exportData().toString()
        assertTrue(store.deleteThread(second.id))
        assertEquals(1, store.threads().size)
        assertTrue(store.memorySessionId() == original)
        val afterDelete = store.memorySessionId()
        assertEquals(1, store.threads().size)
        assertTrue(store.deleteThread(store.activeThreadId()))
        assertTrue(store.memorySessionId() != afterDelete)
        assertTrue(store.deleteThread(store.activeThreadId()))
        assertEquals(1, store.threads().size)
        assertTrue(store.recentReplies().isEmpty())

        assertTrue(store.importData(exported))
        val restored = PetStore(context, defaultUrl = "")
        assertEquals(2, restored.threads().size)
        assertEquals(second.id, restored.activeThreadId())
        assertEquals(second.sessionId, restored.memorySessionId())
        assertEquals(listOf("saved"), restored.messagesForThread().map { it.id })
    }

    @Test
    fun `outbox keeps ordered bounded requests retries attachments and removes only matching answers`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        val now = System.currentTimeMillis()
        val first = PendingRequest(
            "One", "key-1", now, id = "id-1", serverUrl = connection.url,
            threadId = "main",
            attachments = listOf(PendingAttachment(localId = "l1", remoteId = "att-1", remoteUrl = "/api/media/media-1")),
        )
        assertTrue(store.savePending(first))
        val second = PendingRequest(
            "Two", "key-2", now + 1, serverUrl = connection.url,
            autoRetry = true, retryAttempt = 2, nextAttemptAt = now + 5_000,
        )
        assertTrue(store.enqueuePending(second))
        assertEquals(listOf("key-1", "key-2"), store.outbox().map { it.key })
        assertEquals(2, store.outboxCount())
        assertEquals(first, store.pending())
        assertEquals(second, store.pendingByKey("key-2"))

        val updated = first.copy(autoRetry = true, retryAttempt = 3, nextAttemptAt = now + 9_000)
        assertTrue(store.updatePending(updated))
        assertEquals(listOf("key-1", "key-2"), store.outbox().map { it.key })
        assertEquals(updated, store.pending())
        assertEquals(updated, PetStore(context, defaultUrl = "").pending())

        assertTrue(store.saveAnswer(Answer("ans-2", "Answer two", "Two"), second))
        assertEquals(listOf("key-1"), store.outbox().map { it.key })
        store.draft = first.prompt
        assertTrue(store.clearPending(updated))
        assertEquals("", store.draft)
        assertTrue(store.outbox().isEmpty())

        for (i in 0 until 20) {
            assertTrue(store.enqueuePending(PendingRequest("Q$i", "q$i", now, serverUrl = connection.url)))
        }
        assertFalse(store.enqueuePending(PendingRequest("Overflow", "overflow", now, serverUrl = connection.url)))
        assertEquals(20, store.outbox().size)
        assertTrue(store.enqueuePending(PendingRequest("Q0 edited", "q0", now, serverUrl = connection.url)))
        assertEquals(20, store.outbox().size)
        assertEquals("Q0 edited", store.outbox().first().prompt)
        assertTrue(store.removePending("q0"))
        assertEquals(19, store.outbox().size)
    }

    @Test
    fun `legacy single pending migrates into the outbox on next write`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        val legacy = PendingRequest(
            "Legacy", "legacy-key", System.currentTimeMillis(), id = "legacy-id",
            resume = false, serverUrl = connection.url,
        )
        prefs.edit().putString("pending:${connection.url}", legacy.encode()).commit()
        val migrated = PetStore(context, defaultUrl = "")
        assertEquals(legacy, migrated.pending())
        assertTrue(migrated.updatePending(legacy.copy(retryAttempt = 1)))
        assertNull(prefs.getString("pending:${connection.url}", null))
        assertTrue(prefs.getString("outbox:${connection.url}", null) != null)
        assertEquals(1, PetStore(context, defaultUrl = "").outbox().size)
        assertEquals(1, PetStore(context, defaultUrl = "").pending()?.retryAttempt)
    }

    @Test
    fun `history persists result media and deleting a reply prunes its image cache`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        val media = MediaRef("media-1", "/api/media/media-1", "image", "image/png", 42L, 4, 5)
        val answer = Answer("with-media", "Has an image", "Question", savedAt = 1234L, media = listOf(media))
        assertTrue(store.saveAnswer(answer))
        val reopened = PetStore(context, defaultUrl = "")
        assertEquals(answer, reopened.answer())
        assertEquals(listOf(media), reopened.answer()?.media)
        val cached = MediaCache.fileFor(context, connection.url, media)
        cached.parentFile?.mkdirs()
        cached.writeBytes("png".toByteArray())
        val now = System.currentTimeMillis()
        assertTrue(MediaCache.isFresh(cached, now))
        cached.setLastModified(now - MediaCache.TTL_MS - 1_000L)
        assertFalse(MediaCache.isFresh(cached, now))
        cached.setLastModified(now)
        assertTrue(reopened.deleteReply("with-media"))
        assertFalse(cached.exists())
        assertTrue(reopened.recentReplies().isEmpty())
    }

    @Test
    fun `attachment draft list is bounded and clears independently`() {
        val store = PetStore(context, defaultUrl = "")
        assertTrue(store.saveServer(connection))
        val items = (1..5).map { PendingAttachment(localId = "local-$it", bytes = it.toLong()) }
        assertTrue(store.saveDraftAttachments(items))
        assertEquals(4, store.draftAttachments().size)
        assertEquals(4, PetStore(context, defaultUrl = "").draftAttachments().size)
        assertTrue(store.clearDraftAttachments())
        assertTrue(store.draftAttachments().isEmpty())
    }

}
