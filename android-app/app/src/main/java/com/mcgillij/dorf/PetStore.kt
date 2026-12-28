package com.mcgillij.dorf

import android.content.Context
import android.content.SharedPreferences
import java.io.File
import java.util.UUID
import org.json.JSONArray
import org.json.JSONObject

internal object PinCatalog {
    const val SERVICE_HEALTH = "service health"
    const val GPU_LOAD = "gpu load"

    fun canonical(value: String): String {
        val trimmed = value.trim()
        return when (trimmed.lowercase().replace('_', ' ').replace('-', ' ').replace(Regex("\\s+"), " ")) {
            "service health", "services", "health" -> SERVICE_HEALTH
            "gpu load", "gpu", "gpu status" -> GPU_LOAD
            else -> trimmed
        }
    }

    fun isBuiltIn(value: String): Boolean = canonical(value) in setOf(SERVICE_HEALTH, GPU_LOAD)

    fun displayLabel(context: Context, value: String): String = when (canonical(value)) {
        SERVICE_HEALTH -> context.getString(R.string.check_service_health)
        GPU_LOAD -> context.getString(R.string.check_gpu_load)
        else -> value
    }

    fun prompt(value: String): String = when (canonical(value)) {
        SERVICE_HEALTH -> "Service health"
        GPU_LOAD -> "GPU load"
        else -> value
    }
}

internal data class ConversationThread(
    val id: String,
    val title: String,
    val sessionId: String,
    val createdAt: Long,
    val updatedAt: Long,
) {
    fun json(): JSONObject = JSONObject()
        .put("id", id).put("title", title).put("session_id", sessionId)
        .put("created_at", createdAt).put("updated_at", updatedAt)

    companion object {
        fun read(value: JSONObject?): ConversationThread? {
            value ?: return null
            val id = value.optString("id").takeIf { it.matches(DorfApi.LOCAL_ID) } ?: return null
            val session = value.optString("session_id").takeIf { it.matches(DorfApi.SESSION_ID) } ?: return null
            val title = value.optString("title").trim().ifBlank { "New conversation" }.take(80)
            val created = value.optLong("created_at", 0L).coerceAtLeast(0L)
            return ConversationThread(
                id = id, title = title, sessionId = session,
                createdAt = created, updatedAt = maxOf(created, value.optLong("updated_at", created)),
            )
        }
    }
}

internal class PetStore(
    context: Context,
    defaultUrl: String = context.getString(R.string.default_server_url),
) {
    private val appContext = context.applicationContext
    private val preferences = context.getSharedPreferences("dorf", Context.MODE_PRIVATE)
    private val initialDefaultUrl = defaultUrl.let { url ->
        runCatching { Server.fromInput(url).url }.getOrDefault(url)
    }
    // Pin this screen to one base URL, including the path. A different Activity
    // or an upgrade can change the default while a write is still in flight.
    var serverUrl = (preferences.getString("server_url", null) ?: defaultUrl).let { url ->
        runCatching { Server.fromInput(url).url }.getOrDefault(url)
    }
        private set
    private val draftKey get() = "draft:$serverUrl"
    private val pendingKey get() = "pending:$serverUrl"
    private val outboxKey get() = "outbox:$serverUrl"
    private val memorySessionKey get() = "memory_session:$serverUrl"
    private val threadsKey get() = "threads:$serverUrl"
    private val activeThreadKey get() = "active_thread:$serverUrl"
    private val draftAttachmentsKey get() = "attachments_draft:$serverUrl"

    init {
        // Only an explicitly saved connection identifies a legacy draft's owner.
        if (preferences.contains("draft")) {
            val editor = preferences.edit()
            val destination = if (preferences.contains("server_url")) draftKey else "unassigned_draft"
            if (!preferences.contains(destination)) editor.putString(destination, preferences.getString("draft", null))
            editor.remove("draft").apply()
        }
        // Older versions stored an encrypted API token for this same server.
        if (preferences.contains("token") || preferences.contains("token_iv")) {
            preferences.edit().remove("token").remove("token_iv").apply()
        }
    }

    val unassignedDraft: String? get() = preferences.getString("unassigned_draft", null)
    fun claimDraft() = synchronized(lock) {
        val text = unassignedDraft ?: return@synchronized
        preferences.edit().putString(draftKey, text).remove("unassigned_draft").apply()
    }

    var draft: String
        get() = preferences.getString(draftKey, "").orEmpty()
        set(value) = synchronized(lock) { preferences.edit().putString(draftKey, value).apply() }
    var muted: Boolean
        get() = preferences.getBoolean("muted", false)
        set(value) { preferences.edit().putBoolean("muted", value).apply() }

    var appearance: AppearanceMode
        get() = AppearanceMode.fromStorage(preferences.getString(AppearanceMode.KEY, null))
        set(value) { preferences.edit().putString(AppearanceMode.KEY, value.storage).apply() }

    fun server(): Server? = serverUrl.takeIf { it.isNotBlank() }?.let(Server::fromInput)

    fun savedServers(): List<String> {
        val stored = runCatching {
            JSONArray(preferences.getString("saved_servers", "[]").orEmpty())
        }.getOrNull() ?: JSONArray()
        val values = buildList {
            for (i in 0 until stored.length()) {
                val url = stored.optString(i).trim()
                if (url.isNotEmpty()) add(url)
            }
            if (serverUrl.isNotBlank()) add(serverUrl)
        }
        return values.distinct()
    }

    fun saveServer(server: Server): Boolean = synchronized(lock) {
        val editor = preferences.edit().putString("server_url", server.url)
        if (serverUrl != server.url) {
            // Archive the last reply from versions that predate per-server history.
            legacyAnswer()?.let { editor.putString(historyKey, encodeHistory(listOf(it))) }
            editor.removeLegacyAnswer()
        }
        val saved = savedServers().filter { it != server.url }.toMutableList().also { it.add(0, server.url) }
        editor.putString("saved_servers", JSONArray(saved.take(SAVED_SERVER_LIMIT)).toString())
        if (!editor.commit()) return false
        serverUrl = server.url
        return true
    }

    /** Remove one saved server and its local data. Returns whether the change was saved. */
    fun removeServer(url: String): Boolean = synchronized(lock) {
        val normalized = runCatching { Server.fromInput(url).url }.getOrDefault(url)
        val remaining = savedServers().filter { it != normalized }
        val editor = preferences.edit()
        editor.putString("saved_servers", JSONArray(remaining).toString())
        for (key in preferences.all.keys.toList()) {
            if (key.endsWith(":$normalized")) editor.remove(key)
        }
        if (normalized == serverUrl) {
            val next = remaining.firstOrNull().orEmpty()
            editor.putString("server_url", next)
            editor.remove("answer_id").remove("answer_text").remove("answer_prompt")
            serverUrl = next
        }
        val committed = editor.commit()
        if (committed) {
            val prefix = "dorf-${UUID.nameUUIDFromBytes(normalized.toByteArray())}-"
            for (file in appContext.cacheDir?.listFiles().orEmpty()) {
                if (file.name.startsWith(prefix)) file.delete()
            }
            MediaCache.mediaDir(appContext, normalized).deleteRecursively()
            AttachmentProcessor.attachmentDir(appContext, normalized).deleteRecursively()
        }
        committed
    }

    var reference: ReplyReference?
        get() = preferences.getString("reply_context:$serverUrl", null)?.let { ReplyReference.read(JSONObject(it)) }
        set(value) = synchronized(lock) {
            preferences.edit().putString("reply_context:$serverUrl", value?.json()?.toString()).apply()
        }

    // ---------------------------------------------------------------------
    // Conversation threads (per server, each with its own server session_id)
    // ---------------------------------------------------------------------

    private fun newSessionId(): String = UUID.randomUUID().toString().replace("-", "")

    private fun defaultThreadTitle(): String = appContext.getString(R.string.thread_default_title)

    private fun readThreads(url: String): List<ConversationThread> {
        val raw = preferences.getString("threads:$url", null) ?: return emptyList()
        val array = runCatching { JSONArray(raw) }.getOrNull() ?: return emptyList()
        return buildList {
            for (i in 0 until array.length()) ConversationThread.read(array.optJSONObject(i))?.let(::add)
        }.distinctBy { it.id }
    }

    private fun ensureThreads(url: String): List<ConversationThread> {
        val stored = readThreads(url)
        if (stored.isNotEmpty()) return stored
        val legacySession = preferences.getString("memory_session:$url", null)
            ?.takeIf { it.matches(DorfApi.SESSION_ID) }
        val session = legacySession ?: newSessionId()
        val now = System.currentTimeMillis()
        val default = ConversationThread(
            id = DEFAULT_THREAD_ID, title = defaultThreadTitle(), sessionId = session,
            createdAt = now, updatedAt = now,
        )
        preferences.edit()
            .putString("threads:$url", JSONArray().put(default.json()).toString())
            .putString("active_thread:$url", default.id)
            .putString("memory_session:$url", session)
            .commit()
        return listOf(default)
    }

    private fun writeThreads(url: String, threads: List<ConversationThread>, activeId: String): Boolean {
        val active = threads.firstOrNull { it.id == activeId } ?: threads.firstOrNull()
            ?: return false
        val array = JSONArray()
        for (thread in threads) array.put(thread.json())
        return preferences.edit()
            .putString("threads:$url", array.toString())
            .putString("active_thread:$url", active.id)
            .putString("memory_session:$url", active.sessionId)
            .commit()
    }

    fun threads(): List<ConversationThread> = synchronized(lock) {
        ensureThreads(serverUrl)
    }

    private fun activeThreadIdFor(url: String): String {
        val threads = ensureThreads(url)
        val stored = preferences.getString("active_thread:$url", null)
        return stored?.takeIf { id -> threads.any { it.id == id } } ?: threads.first().id
    }

    fun activeThreadId(): String = synchronized(lock) { activeThreadIdFor(serverUrl) }

    fun activeThread(): ConversationThread = synchronized(lock) {
        val threads = ensureThreads(serverUrl)
        val id = activeThreadIdFor(serverUrl)
        threads.firstOrNull { it.id == id } ?: threads.first()
    }

    fun createThread(title: String = ""): ConversationThread = synchronized(lock) {
        val current = ensureThreads(serverUrl).toMutableList()
        val now = System.currentTimeMillis()
        var id = "t" + UUID.randomUUID().toString().replace("-", "").take(24)
        while (current.any { it.id == id }) id = "t" + UUID.randomUUID().toString().replace("-", "").take(24)
        val thread = ConversationThread(
            id = id,
            title = title.trim().ifEmpty { defaultThreadTitle() }.take(80),
            sessionId = newSessionId(),
            createdAt = now,
            updatedAt = now,
        )
        current.add(thread)
        writeThreads(serverUrl, current, thread.id)
        thread
    }

    fun switchThread(id: String): Boolean = synchronized(lock) {
        val threads = ensureThreads(serverUrl)
        if (threads.none { it.id == id }) return false
        writeThreads(serverUrl, threads, id)
    }

    fun renameThread(id: String, title: String): Boolean = synchronized(lock) {
        val trimmed = title.trim().take(80)
        if (trimmed.isEmpty()) return false
        val threads = ensureThreads(serverUrl)
        if (threads.none { it.id == id }) return false
        val updated = threads.map { thread ->
            if (thread.id == id) thread.copy(title = trimmed, updatedAt = System.currentTimeMillis()) else thread
        }
        writeThreads(serverUrl, updated, activeThreadIdFor(serverUrl))
        true
    }

    fun deleteThread(id: String): Boolean = synchronized(lock) {
        val threads = ensureThreads(serverUrl)
        if (threads.none { it.id == id }) return false
        var remaining = threads.filter { it.id != id }
        if (remaining.isEmpty()) {
            val now = System.currentTimeMillis()
            remaining = listOf(
                ConversationThread(
                    id = DEFAULT_THREAD_ID, title = defaultThreadTitle(),
                    sessionId = newSessionId(), createdAt = now, updatedAt = now,
                )
            )
        }
        val active = preferences.getString(activeThreadKey, null)
            ?.takeIf { candidate -> remaining.any { it.id == candidate } }
            ?: remaining.first().id
        val remainingReplies = recentReplies().filter { !belongsToThread(it, id) }
        val array = JSONArray()
        for (thread in remaining) array.put(thread.json())
        val committed = preferences.edit()
            .putString(historyKey, encodeHistory(remainingReplies))
            .putString(threadsKey, array.toString())
            .putString(activeThreadKey, active)
            .putString(memorySessionKey, remaining.first { it.id == active }.sessionId)
            .commit()
        if (committed) {
            pruneAudioCache()
            pruneMediaCache()
        }
        committed
    }

    private fun belongsToThread(reply: Answer, id: String): Boolean =
        if (id == DEFAULT_THREAD_ID) reply.threadId == null || reply.threadId == id else reply.threadId == id

    /** Chronological (oldest first) turns for one thread, used by the chat timeline. */
    fun messagesForThread(threadId: String? = null): List<Answer> = synchronized(lock) {
        val id = threadId ?: activeThreadIdFor(serverUrl)
        recentReplies().filter { belongsToThread(it, id) }.reversed()
    }

    fun memorySessionId(): String = synchronized(lock) {
        val threads = ensureThreads(serverUrl)
        val id = activeThreadIdFor(serverUrl)
        (threads.firstOrNull { it.id == id } ?: threads.first()).sessionId
    }

    // ---------------------------------------------------------------------
    // Draft attachments (per server, bounded to the contract's maximum)
    // ---------------------------------------------------------------------

    private fun readDraftAttachments(url: String): List<PendingAttachment> {
        val raw = preferences.getString("attachments_draft:$url", null) ?: return emptyList()
        val array = runCatching { JSONArray(raw) }.getOrNull() ?: return emptyList()
        return PendingAttachment.readList(array)
    }

    fun draftAttachments(): List<PendingAttachment> = readDraftAttachments(serverUrl)

    fun saveDraftAttachments(items: List<PendingAttachment>): Boolean = synchronized(lock) {
        val array = JSONArray()
        for (item in items.take(DorfApi.MAX_ATTACHMENTS)) array.put(item.json())
        val committed = preferences.edit().putString(draftAttachmentsKey, array.toString()).commit()
        if (committed) pruneAttachmentFiles()
        committed
    }

    fun clearDraftAttachments(): Boolean = synchronized(lock) {
        val committed = preferences.edit().remove(draftAttachmentsKey).commit()
        if (committed) pruneAttachmentFiles()
        committed
    }

    // ---------------------------------------------------------------------
    // Pins
    // ---------------------------------------------------------------------

    /** Canonical pin IDs, with localized labels presented separately. */
    fun pinnedIds(): List<String> {
        val stored = preferences.getString("pins:$serverUrl", null)
            ?: return listOf(PinCatalog.SERVICE_HEALTH, PinCatalog.GPU_LOAD)
        val items = runCatching { JSONArray(stored) }.getOrNull()
            ?: return listOf(PinCatalog.SERVICE_HEALTH, PinCatalog.GPU_LOAD)
        val values = buildList {
            for (i in 0 until items.length()) {
                val item = items.optString(i).trim()
                if (item.isNotEmpty()) add(PinCatalog.canonical(item))
            }
        }.distinct()
        return values
    }

    fun pinned(): List<String> = pinnedIds().map { PinCatalog.displayLabel(appContext, it) }

    fun savePins(pins: List<String>) {
        val ids = pins.map(PinCatalog::canonical).distinct()
        require(ids.size <= 3)
        preferences.edit().putString("pins:$serverUrl", JSONArray(ids).toString()).apply()
    }

    // ---------------------------------------------------------------------
    // Outbox (bounded per-server queue with legacy single-pending migration)
    // ---------------------------------------------------------------------

    private fun decodePending(encoded: String?): PendingRequest? =
        encoded?.let { runCatching { PendingRequest.decode(it) }.getOrNull() }

    private fun readOutboxFor(url: String): List<PendingRequest> {
        val encoded = preferences.getString("outbox:$url", null)
        if (encoded != null) {
            val array = runCatching { JSONArray(encoded) }.getOrNull() ?: return emptyList()
            return buildList {
                for (i in 0 until minOf(array.length(), OUTBOX_LIMIT)) {
                    val item = array.optString(i)
                    decodePending(item)?.let { request ->
                        when (request.serverUrl) {
                            url -> add(request)
                            null -> add(request.copy(resume = false))
                            else -> Unit
                        }
                    }
                }
            }.distinctBy { it.key }.take(OUTBOX_LIMIT)
        }
        // Migrate the legacy single pending slot lazily.
        val legacy = decodePending(preferences.getString("pending:$url", null))
        if (legacy != null) {
            return when (legacy.serverUrl) {
                url -> listOf(legacy)
                null -> listOf(legacy.copy(resume = false))
                else -> emptyList()
            }
        }
        val global = preferences.getString("pending", null)
        if (global != null && url == serverUrl) {
            val request = decodePending(global) ?: return emptyList()
            return when (request.serverUrl) {
                url -> listOf(request)
                null -> listOf(request.copy(resume = false))
                else -> emptyList()
            }
        }
        return emptyList()
    }

    private fun putOutbox(editor: SharedPreferences.Editor, url: String, requests: List<PendingRequest>) {
        val limited = requests.take(OUTBOX_LIMIT)
        if (limited.isEmpty()) {
            editor.remove("outbox:$url")
        } else {
            val array = JSONArray()
            for (request in limited) array.put(request.encode())
            editor.putString("outbox:$url", array.toString())
        }
        // Drop the legacy single-pending slots after migrating their work into the outbox.
        editor.remove("pending:$url").remove("pending")
    }

    private fun commitOutbox(url: String, requests: List<PendingRequest>): Boolean = synchronized(lock) {
        val editor = preferences.edit()
        putOutbox(editor, url, requests)
        editor.commit()
    }

    /** Ordered pending prompts for the current server. */
    fun outbox(): List<PendingRequest> = synchronized(lock) { readOutboxFor(serverUrl) }

    fun outboxCount(): Int = outbox().size

    fun pending(): PendingRequest? = synchronized(lock) { readOutboxFor(serverUrl).firstOrNull() }

    fun pendingByKey(key: String): PendingRequest? = synchronized(lock) {
        readOutboxFor(serverUrl).firstOrNull { it.key == key }
    }

    fun savePending(request: PendingRequest, replace: Boolean = true): Boolean = synchronized(lock) {
        if (request.serverUrl != serverUrl) return false
        val current = readOutboxFor(serverUrl)
        val index = current.indexOfFirst { it.key == request.key }
        if (!replace && index < 0) return false
        val existing = current.getOrNull(index)
        val updated = if (existing?.id != null) request.copy(id = existing.id) else request
        val next = when {
            index >= 0 -> current.toMutableList().apply { set(index, updated) }
            replace -> listOf(updated)
            else -> return false
        }
        commitOutbox(serverUrl, next)
    }

    /** Append a new prompt to the per-server outbox without discarding queued work. */
    fun enqueuePending(request: PendingRequest): Boolean = synchronized(lock) {
        if (request.serverUrl != serverUrl) return false
        val current = readOutboxFor(serverUrl)
        val index = current.indexOfFirst { it.key == request.key }
        if (index >= 0) {
            val existing = current[index]
            val updated = if (existing.id != null) request.copy(id = existing.id) else request
            return commitOutbox(serverUrl, current.toMutableList().apply { set(index, updated) })
        }
        if (current.size >= OUTBOX_LIMIT) return false
        commitOutbox(serverUrl, current + request)
    }

    fun updatePending(request: PendingRequest): Boolean = savePending(request, replace = false)

    fun clearPending(request: PendingRequest? = null): Boolean = synchronized(lock) {
        val current = readOutboxFor(serverUrl)
        val editor = preferences.edit()
        if (request == null) {
            putOutbox(editor, serverUrl, emptyList())
        } else {
            if (current.none { it.key == request.key }) return true
            putOutbox(editor, serverUrl, current.filter { it.key != request.key })
            if (draft == request.prompt && reference == request.reference) {
                editor.remove(draftKey).remove("reply_context:$serverUrl").remove(draftAttachmentsKey)
            }
        }
        val committed = editor.commit()
        if (committed) pruneAttachmentFiles()
        committed
    }

    fun removePending(key: String): Boolean = synchronized(lock) {
        val current = readOutboxFor(serverUrl)
        if (current.none { it.key == key }) return false
        val committed = commitOutbox(serverUrl, current.filter { it.key != key })
        if (committed) pruneAttachmentFiles()
        committed
    }

    fun capabilities(url: String = serverUrl): ServerCapabilities? =
        ServerCapabilities.parseCached(preferences.getString("capabilities:$url", null))

    fun saveCapabilities(url: String, capabilities: ServerCapabilities): Boolean = synchronized(lock) {
        preferences.edit().putString("capabilities:$url", capabilities.json().toString()).commit()
    }

    // ---------------------------------------------------------------------
    // Reply history
    // ---------------------------------------------------------------------

    private val historyKey: String get() = "reply_history:$serverUrl"

    private fun legacyAnswer(): Answer? {
        val id = preferences.getString("answer_id", null) ?: return null
        if (!id.matches(DorfApi.REQUEST_ID)) return null
        return Answer(id, preferences.getString("answer_text", "").orEmpty(), preferences.getString("answer_prompt", null))
    }

    fun recentReplies(): List<Answer> = recentRepliesFor(serverUrl)

    private fun recentRepliesFor(url: String): List<Answer> {
        val encoded = preferences.getString("reply_history:$url", null)
        if (encoded == null) return if (url == serverUrl) listOfNotNull(legacyAnswer()) else emptyList()
        val items = try {
            JSONArray(encoded)
        } catch (_: org.json.JSONException) {
            return emptyList()
        }
        return parseHistory(items)
    }

    private fun parseHistory(items: JSONArray): List<Answer> = buildList {
        for (i in 0 until minOf(items.length(), HISTORY_LIMIT)) {
            parseAnswer(items.optJSONObject(i))?.let(::add)
        }
    }

    private fun parseAnswer(entry: JSONObject?): Answer? {
        entry ?: return null
        val id = entry.optString("id")
        val text = entry.opt("text") as? String ?: return null
        if (!id.matches(DorfApi.REQUEST_ID)) return null
        return Answer(
            id, text, entry.opt("prompt") as? String,
            ResultCard.read(entry.optJSONObject("card")),
            entry.optBoolean("speech_on_demand"),
            parseLinks(entry.optJSONArray("links")),
            entry.optLong("saved_at", 0L),
            MediaRef.readList(entry.optJSONArray("media")),
            (entry.opt("thread_id") as? String)?.takeIf { it.matches(DorfApi.LOCAL_ID) },
            entry.optInt("prompt_attachments", 0).coerceIn(0, DorfApi.MAX_ATTACHMENTS),
        )
    }

    private fun parseLinks(array: JSONArray?): List<String> {
        if (array == null) return emptyList()
        return buildList {
            for (i in 0 until array.length()) {
                val url = array.optString(i).trim()
                if (url.startsWith("https://", ignoreCase = true) ||
                    url.startsWith("http://", ignoreCase = true)
                ) add(url)
            }
        }.distinctBy { it.lowercase() }.take(5)
    }

    private fun encodeHistory(entries: List<Answer>): String = encodeHistoryArray(entries).toString()

    private fun encodeHistoryArray(entries: List<Answer>): JSONArray {
        val array = JSONArray()
        for (entry in entries) array.put(answerJson(entry))
        return array
    }

    private fun answerJson(entry: Answer): JSONObject {
        val links = JSONArray()
        for (link in entry.links) links.put(link)
        val media = JSONArray()
        for (item in entry.media) media.put(item.json())
        val json = JSONObject().put("id", entry.id).put("text", entry.text).put("prompt", entry.prompt)
            .put("card", entry.card?.json()).put("speech_on_demand", entry.speechOnDemand)
            .put("links", links).put("saved_at", entry.savedAt)
            .put("media", media)
        entry.threadId?.let { json.put("thread_id", it) }
        if (entry.promptAttachmentCount > 0) json.put("prompt_attachments", entry.promptAttachmentCount)
        return json
    }

    private fun SharedPreferences.Editor.removeLegacyAnswer() =
        remove("answer_text").remove("answer_id").remove("answer_prompt")

    fun answer(): Answer? = recentReplies().firstOrNull()

    fun saveAnswer(answer: Answer, request: PendingRequest? = null): Boolean = synchronized(lock) {
        if (request != null && request.serverUrl != serverUrl) return false
        val threads = ensureThreads(serverUrl).toMutableList()
        val activeId = activeThreadIdFor(serverUrl)
        val targetThreadId = request?.threadId?.takeIf { tid -> threads.any { it.id == tid } }
            ?: answer.threadId?.takeIf { tid -> threads.any { it.id == tid } }
            ?: activeId
        val storedThreadId = targetThreadId.takeUnless { it == DEFAULT_THREAD_ID }
        val entry = answer.copy(
            threadId = storedThreadId,
            promptAttachmentCount = maxOf(
                answer.promptAttachmentCount,
                request?.attachments?.size ?: 0,
            ),
        )
        val updatedThreads = threads.map { thread ->
            if (thread.id == targetThreadId) {
                val now = System.currentTimeMillis()
                val stamp = maxOf(now, entry.savedAt.takeIf { it > 0L } ?: now)
                val currentTitle = thread.title.trim()
                val newTitle = if (currentTitle.isEmpty() || currentTitle == defaultThreadTitle()) {
                    entry.prompt?.trim()?.take(60)?.ifEmpty { null } ?: thread.title
                } else {
                    thread.title
                }
                thread.copy(title = newTitle.take(80), updatedAt = maxOf(thread.updatedAt, stamp))
            } else {
                thread
            }
        }
        val recent = listOf(entry) + recentReplies().filter { it.id != entry.id }.take(HISTORY_LIMIT - 1)
        val editor = preferences.edit().putString(historyKey, encodeHistory(recent)).removeLegacyAnswer()
        // Save threads inline with the history transaction.
        val threadArray = JSONArray()
        for (thread in updatedThreads) threadArray.put(thread.json())
        editor.putString(threadsKey, threadArray.toString())
        if (request != null) {
            val outbox = readOutboxFor(serverUrl)
            if (outbox.any { it.key == request.key }) {
                putOutbox(editor, serverUrl, outbox.filter { it.key != request.key })
                if (request.prompt == draft && request.reference == reference) {
                    editor.remove(draftKey).remove("reply_context:$serverUrl").remove(draftAttachmentsKey)
                }
            }
        }
        val committed = editor.commit()
        if (committed) {
            pruneAudioCache()
            pruneMediaCache()
            pruneAttachmentFiles()
        }
        committed
    }

    fun deleteReply(id: String): Boolean = synchronized(lock) {
        val remaining = recentReplies().filter { it.id != id }
        val committed = preferences.edit().putString(historyKey, encodeHistory(remaining)).commit()
        if (committed) {
            pruneAudioCache()
            pruneMediaCache()
        }
        committed
    }

    fun clearHistory(): Boolean = synchronized(lock) {
        val committed = preferences.edit().remove(historyKey).remove("reply_context:$serverUrl")
            .remove(memorySessionKey).remove(threadsKey).remove(activeThreadKey).removeLegacyAnswer().commit()
        if (committed) {
            pruneAudioCache()
            pruneMediaCache()
        }
        committed
    }

    /** Restore a deleted reply at its old position for undo. */
    fun restoreReply(reply: Answer, index: Int = 0): Boolean = synchronized(lock) {
        val remaining = recentReplies().filter { it.id != reply.id }
        val restored = remaining.toMutableList().apply {
            add(index.coerceIn(0, size), reply)
        }.take(HISTORY_LIMIT)
        val committed = preferences.edit().putString(historyKey, encodeHistory(restored)).commit()
        if (committed) pruneAudioCache()
        committed
    }

    /** Remove cached WAV files that no longer belong to a saved reply. */
    fun pruneAudioCache(): Int {
        val directory = appContext.cacheDir ?: return 0
        val prefix = "dorf-${UUID.nameUUIDFromBytes(serverUrl.toByteArray())}-"
        val active = recentReplies().map { "$prefix${it.id}.wav" }.toSet()
        var removed = 0
        for (file in directory.listFiles().orEmpty()) {
            if (!file.name.startsWith(prefix) || file.name.endsWith(".tmp")) continue
            if (file.name !in active && file.delete()) removed++
        }
        return removed
    }

    private fun pruneMediaCache(): Int {
        val active = recentReplies().flatMap { reply -> reply.media.map { it.id } }.toSet()
        return MediaCache.prune(appContext, serverUrl, active)
    }

    private fun pruneAttachmentFiles(): Int {
        val active = buildSet {
            for (url in savedServers() + serverUrl) {
                for (item in readDraftAttachments(url)) item.path?.let(::add)
                for (request in readOutboxFor(url)) {
                    for (item in request.attachments) item.path?.let(::add)
                }
            }
        }
        return AttachmentFiles.prune(appContext, active)
    }

    fun audioCacheFiles(): List<File> = appContext.cacheDir?.listFiles().orEmpty()
        .filter { it.isFile && ((it.name.startsWith("dorf-") && it.name.endsWith(".wav")) ||
            (it.name.startsWith("speech-") && it.name.endsWith(".tmp"))) }

    fun audioCacheStats(): Pair<Int, Long> {
        val files = audioCacheFiles()
        return files.size to files.sumOf { it.length() }
    }

    /** Remove every cached reply WAV and stale speech download on this device. */
    fun clearAudioCache(): Int {
        val files = audioCacheFiles()
        var removed = 0
        for (file in files) if (file.delete()) removed++
        return removed
    }

    /** Remove cached WAV files that do not match any reply in any saved server. */
    fun pruneOrphanedAudio(): Int {
        val directory = appContext.cacheDir ?: return 0
        val active = buildSet {
            for (url in savedServers()) {
                val prefix = "dorf-${UUID.nameUUIDFromBytes(url.toByteArray())}-"
                for (reply in recentRepliesFor(url)) add("$prefix${reply.id}.wav")
            }
        }
        var removed = 0
        for (file in directory.listFiles().orEmpty()) {
            if (!file.isFile || !file.name.startsWith("dorf-") || !file.name.endsWith(".wav")) continue
            if (file.name !in active && file.delete()) removed++
        }
        for (file in directory.listFiles().orEmpty()) {
            if (file.isFile && file.name.startsWith("speech-") && file.name.endsWith(".tmp") && file.delete()) removed++
        }
        for (url in savedServers()) {
            val ids = recentRepliesFor(url).flatMap { reply -> reply.media.map { it.id } }.toSet()
            removed += MediaCache.prune(appContext, url, ids)
        }
        return removed
    }

    fun clearAllLocalData(): Boolean = synchronized(lock) {
        val cleared = preferences.edit().clear().commit()
        if (!cleared) return false
        serverUrl = initialDefaultUrl
        for (file in audioCacheFiles()) file.delete()
        MediaCache.clearAll(appContext)
        AttachmentFiles.clearAll(appContext)
        true
    }

    fun exportData(): JSONObject = synchronized(lock) {
        val urls = (savedServers() + preferences.all.keys.mapNotNull { key ->
            when {
                key.startsWith("reply_history:") -> key.removePrefix("reply_history:")
                key.startsWith("draft:") -> key.removePrefix("draft:")
                key.startsWith("pins:") -> key.removePrefix("pins:")
                key.startsWith("threads:") -> key.removePrefix("threads:")
                else -> null
            }
        }).filter { it.isNotBlank() }.distinct()
        val servers = JSONObject()
        for (url in urls) {
            val entry = JSONObject()
            entry.put("draft", preferences.getString("draft:$url", "").orEmpty())
            preferences.getString("reply_context:$url", null)?.let { encoded ->
                runCatching { entry.put("reference", JSONObject(encoded)) }
            }
            val pins = runCatching { JSONArray(preferences.getString("pins:$url", "[]")) }.getOrNull() ?: JSONArray()
            entry.put("pins", pins)
            entry.put("history", encodeHistoryArray(recentRepliesFor(url)))
            val threads = readThreads(url)
            if (threads.isNotEmpty()) {
                val array = JSONArray()
                for (thread in threads) array.put(thread.json())
                entry.put("threads", array)
                preferences.getString("active_thread:$url", null)?.let { active ->
                    if (threads.any { it.id == active }) entry.put("active_thread", active)
                }
            }
            preferences.getString("capabilities:$url", null)?.let { encoded ->
                runCatching { entry.put("capabilities", JSONObject(encoded)) }
            }
            preferences.getString("memory_session:$url", null)?.let { session ->
                if (session.matches(DorfApi.SESSION_ID)) entry.put("memory_session", session)
            }
            servers.put(url, entry)
        }
        JSONObject()
            .put("format", EXPORT_FORMAT)
            .put("version", EXPORT_VERSION)
            .put("exported_at", System.currentTimeMillis())
            .put("appearance", appearance.storage)
            .put("muted", muted)
            .put("current_server", serverUrl.takeIf { it.isNotBlank() })
            .put("unassigned_draft", unassignedDraft)
            .put("servers", servers)
    }

    /** Replace local settings and history from a backup created by [exportData]. */
    fun importData(encoded: String): Boolean {
        val root = runCatching { JSONObject(encoded) }.getOrNull() ?: return false
        if (root.optString("format") != EXPORT_FORMAT || root.optInt("version", 0) != EXPORT_VERSION) return false
        val servers = root.optJSONObject("servers") ?: return false
        val parsed = buildList {
            val keys = servers.keys()
            while (keys.hasNext()) {
                val raw = keys.next()
                val normalized = runCatching { Server.fromInput(raw).url }.getOrNull() ?: continue
                val entry = servers.optJSONObject(raw) ?: continue
                val history = entry.optJSONArray("history")?.let { parseHistory(it) } ?: emptyList()
                val pins = buildList {
                    val array = entry.optJSONArray("pins") ?: return@buildList
                    for (i in 0 until array.length()) {
                        val value = array.optString(i).trim()
                        if (value.isNotEmpty()) add(PinCatalog.canonical(value))
                    }
                }.distinct().take(3)
                val reference = entry.optJSONObject("reference")?.let { value ->
                    runCatching { ReplyReference.read(value)?.json()?.toString() }.getOrNull()
                }
                val capabilities = entry.optJSONObject("capabilities")?.let { value ->
                    runCatching { ServerCapabilities.parse(value).json().toString() }.getOrNull()
                }
                val session = (entry.opt("memory_session") as? String)
                    ?.takeIf { it.matches(DorfApi.SESSION_ID) }
                val threads = buildList {
                    val array = entry.optJSONArray("threads") ?: return@buildList
                    for (i in 0 until array.length()) ConversationThread.read(array.optJSONObject(i))?.let(::add)
                }.distinctBy { it.id }
                val activeThread = (entry.opt("active_thread") as? String)
                    ?.takeIf { active -> threads.any { it.id == active } }
                    ?: threads.firstOrNull()?.id
                add(
                    ImportedServer(
                        normalized,
                        entry.optString("draft"),
                        reference,
                        pins,
                        history,
                        capabilities,
                        threads.firstOrNull { it.id == activeThread }?.sessionId ?: session,
                        threads,
                        activeThread,
                    )
                )
            }
        }
        if (servers.length() > 0 && parsed.isEmpty()) return false
        val importedCurrent = root.opt("current_server") as? String
        val current = parsed.firstOrNull { it.url == runCatching { Server.fromInput(importedCurrent.orEmpty()).url }.getOrNull() }
            ?: parsed.firstOrNull { it.url == serverUrl }
            ?: parsed.firstOrNull()
        synchronized(lock) {
            val editor = preferences.edit()
            for (key in preferences.all.keys.toList()) {
                if (key.startsWith("reply_history:") || key.startsWith("draft:") ||
                    key.startsWith("pins:") || key.startsWith("reply_context:") ||
                    key.startsWith("capabilities:") || key.startsWith("memory_session:") ||
                    key.startsWith("pending:") || key.startsWith("outbox:") ||
                    key.startsWith("threads:") || key.startsWith("active_thread:") ||
                    key.startsWith("attachments_draft:")
                ) editor.remove(key)
            }
            editor.remove("pending").remove("answer_id").remove("answer_text").remove("answer_prompt")
            editor.remove("unassigned_draft")
            val savedUrls = parsed.map { it.url }
            editor.putString("saved_servers", JSONArray(savedUrls.take(SAVED_SERVER_LIMIT)).toString())
            editor.putString("server_url", current?.url ?: initialDefaultUrl)
            if (current != null) {
                if (current.draft.isNotEmpty()) editor.putString("draft:${current.url}", current.draft)
                current.reference?.let { editor.putString("reply_context:${current.url}", it) }
            }
            for (server in parsed) {
                editor.putString("draft:${server.url}", server.draft)
                server.reference?.let { editor.putString("reply_context:${server.url}", it) }
                editor.putString("pins:${server.url}", JSONArray(server.pins).toString())
                editor.putString("reply_history:${server.url}", encodeHistory(server.history))
                if (server.threads.isNotEmpty()) {
                    val array = JSONArray()
                    for (thread in server.threads) array.put(thread.json())
                    editor.putString("threads:${server.url}", array.toString())
                    server.activeThread?.let { editor.putString("active_thread:${server.url}", it) }
                }
                server.capabilities?.let { editor.putString("capabilities:${server.url}", it) }
                server.session?.let { editor.putString("memory_session:${server.url}", it) }
            }
            val appearance = root.opt("appearance") as? String
            editor.putString(AppearanceMode.KEY, AppearanceMode.fromStorage(appearance).storage)
            editor.putBoolean("muted", root.optBoolean("muted", false))
            (root.opt("unassigned_draft") as? String)?.takeIf { it.isNotBlank() }?.let {
                editor.putString("unassigned_draft", it)
            }
            if (!editor.commit()) return false
            serverUrl = current?.url ?: initialDefaultUrl
        }
        pruneOrphanedAudio()
        return true
    }

    fun localDataSummary(): LocalDataSummary {
        val (files, bytes) = audioCacheStats()
        val active = buildSet {
            for (url in savedServers()) {
                val prefix = "dorf-${UUID.nameUUIDFromBytes(url.toByteArray())}-"
                for (reply in recentRepliesFor(url)) add("$prefix${reply.id}.wav")
            }
        }
        val orphans = appContext.cacheDir?.listFiles().orEmpty().count {
            it.isFile && it.name.startsWith("dorf-") && it.name.endsWith(".wav") && it.name !in active
        }
        return LocalDataSummary(
            replies = recentReplies().size,
            pins = pinnedIds().size,
            servers = savedServers().count { it.isNotBlank() },
            audioFiles = files,
            audioBytes = bytes,
            orphanAudioFiles = orphans,
        )
    }

    private companion object {
        const val EXPORT_FORMAT = "dorf-backup"
        const val EXPORT_VERSION = 1
        // Stores for multiple windows share the same preferences and transaction lock.
        val lock = Any()
        const val SAVED_SERVER_LIMIT = 10
        const val OUTBOX_LIMIT = 20
        const val DEFAULT_THREAD_ID = "main"
    }
}

private data class ImportedServer(
    val url: String,
    val draft: String,
    val reference: String?,
    val pins: List<String>,
    val history: List<Answer>,
    val capabilities: String?,
    val session: String?,
    val threads: List<ConversationThread>,
    val activeThread: String?,
)

internal data class LocalDataSummary(
    val replies: Int,
    val pins: Int,
    val servers: Int,
    val audioFiles: Int,
    val audioBytes: Long,
    val orphanAudioFiles: Int,
)

private const val HISTORY_LIMIT = 20
