package com.mcgillij.dorf

import android.content.Context
import android.content.SharedPreferences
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

internal class PetStore(
    context: Context,
    defaultUrl: String = context.getString(R.string.default_server_url),
) {
    private val appContext = context.applicationContext
    private val preferences = context.getSharedPreferences("dorf", Context.MODE_PRIVATE)
    // Pin this screen to one base URL, including the path. A different Activity
    // or an upgrade can change the default while a write is still in flight.
    var serverUrl = (preferences.getString("server_url", null) ?: defaultUrl).let { url ->
        runCatching { Server.fromInput(url).url }.getOrDefault(url)
    }
        private set
    private val draftKey get() = "draft:$serverUrl"
    private val pendingKey get() = "pending:$serverUrl"
    private val memorySessionKey get() = "memory_session:$serverUrl"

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

    /** Remove one saved server and its local data. Returns the remaining active URL. */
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
        }
        committed
    }

    var reference: ReplyReference?
        get() = preferences.getString("reply_context:$serverUrl", null)?.let { ReplyReference.read(JSONObject(it)) }
        set(value) = synchronized(lock) {
            preferences.edit().putString("reply_context:$serverUrl", value?.json()?.toString()).apply()
        }

    fun memorySessionId(): String = synchronized(lock) {
        val stored = preferences.getString(memorySessionKey, null)
        if (stored != null && stored.matches(DorfApi.SESSION_ID)) return@synchronized stored
        val generated = UUID.randomUUID().toString().replace("-", "")
        preferences.edit().putString(memorySessionKey, generated).commit()
        generated
    }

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

    fun pending(): PendingRequest? = runCatching {
        val encoded = preferences.getString(pendingKey, null) ?: preferences.getString("pending", null)
        encoded?.let(PendingRequest::decode)?.let { request ->
            when (request.serverUrl) {
                serverUrl -> request
                null -> request.copy(resume = false)
                else -> null
            }
        }
    }.getOrNull()

    fun savePending(request: PendingRequest, replace: Boolean = true): Boolean = synchronized(lock) {
        if (request.serverUrl != serverUrl) return false
        val current = pending()
        if (!replace && current?.key != request.key) return false
        val updated = if (current?.key == request.key && current.id != null) request.copy(id = current.id) else request
        return preferences.edit().putString(pendingKey, updated.encode()).remove("pending").commit()
    }

    fun clearPending(request: PendingRequest? = null): Boolean = synchronized(lock) {
        val editor = preferences.edit()
        if (request == null || pending()?.key == request.key) {
            editor.remove(pendingKey).remove("pending")
            if (request != null && draft == request.prompt && reference == request.reference) {
                editor.remove(draftKey).remove("reply_context:$serverUrl")
            }
        }
        editor.commit()
    }

    fun capabilities(url: String = serverUrl): ServerCapabilities? =
        ServerCapabilities.parseCached(preferences.getString("capabilities:$url", null))

    fun saveCapabilities(url: String, capabilities: ServerCapabilities): Boolean = synchronized(lock) {
        preferences.edit().putString("capabilities:$url", capabilities.json().toString()).commit()
    }

    private val historyKey: String get() = "reply_history:$serverUrl"

    private fun legacyAnswer(): Answer? {
        val id = preferences.getString("answer_id", null) ?: return null
        if (!id.matches(DorfApi.REQUEST_ID)) return null
        return Answer(id, preferences.getString("answer_text", "").orEmpty(), preferences.getString("answer_prompt", null))
    }

    fun recentReplies(): List<Answer> {
        val encoded = preferences.getString(historyKey, null) ?: return listOfNotNull(legacyAnswer())
        val items = try {
            JSONArray(encoded)
        } catch (_: org.json.JSONException) {
            return emptyList()
        }
        return buildList {
            for (i in 0 until minOf(items.length(), HISTORY_LIMIT)) {
                val entry = items.optJSONObject(i) ?: continue
                val id = entry.optString("id")
                val text = entry.opt("text") as? String ?: continue
                if (id.matches(DorfApi.REQUEST_ID)) add(
                    Answer(
                        id, text, entry.opt("prompt") as? String,
                        ResultCard.read(entry.optJSONObject("card")),
                        entry.optBoolean("speech_on_demand"),
                        parseLinks(entry.optJSONArray("links")),
                        entry.optLong("saved_at", 0L),
                    )
                )
            }
        }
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

    private fun encodeHistory(entries: List<Answer>): String {
        val array = JSONArray()
        for (entry in entries) {
            val links = JSONArray()
            for (link in entry.links) links.put(link)
            array.put(
                JSONObject().put("id", entry.id).put("text", entry.text).put("prompt", entry.prompt)
                    .put("card", entry.card?.json()).put("speech_on_demand", entry.speechOnDemand)
                    .put("links", links).put("saved_at", entry.savedAt)
            )
        }
        return array.toString()
    }

    private fun SharedPreferences.Editor.removeLegacyAnswer() =
        remove("answer_text").remove("answer_id").remove("answer_prompt")

    fun answer(): Answer? = recentReplies().firstOrNull()

    fun saveAnswer(answer: Answer, request: PendingRequest? = null): Boolean = synchronized(lock) {
        if (request != null && request.serverUrl != serverUrl) return false
        val recent = listOf(answer) + recentReplies().filter { it.id != answer.id }.take(HISTORY_LIMIT - 1)
        val editor = preferences.edit().putString(historyKey, encodeHistory(recent)).removeLegacyAnswer()
        if (request != null && pending()?.key == request.key) {
            editor.remove(pendingKey)
            if (request.prompt == draft && request.reference == reference) {
                editor.remove(draftKey).remove("reply_context:$serverUrl")
            }
        }
        val committed = editor.commit()
        if (committed) pruneAudioCache()
        committed
    }

    fun deleteReply(id: String): Boolean = synchronized(lock) {
        val remaining = recentReplies().filter { it.id != id }
        val committed = preferences.edit().putString(historyKey, encodeHistory(remaining)).commit()
        if (committed) pruneAudioCache()
        committed
    }

    fun clearHistory(): Boolean = synchronized(lock) {
        val committed = preferences.edit().remove(historyKey).remove("reply_context:$serverUrl")
            .remove(memorySessionKey).removeLegacyAnswer().commit()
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

    private companion object {
        // Stores for multiple windows share the same preferences and transaction lock.
        val lock = Any()
        const val SAVED_SERVER_LIMIT = 10
    }
}

private const val HISTORY_LIMIT = 20
