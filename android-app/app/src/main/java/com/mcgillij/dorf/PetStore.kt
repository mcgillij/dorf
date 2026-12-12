package com.mcgillij.dorf

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject

internal class PetStore(
    context: Context,
    defaultUrl: String = context.getString(R.string.default_server_url),
) {
    private val preferences = context.getSharedPreferences("dorf", Context.MODE_PRIVATE)
    // Pin this screen to one base URL, including the path. A different Activity
    // or an upgrade can change the default while a write is still in flight.
    var serverUrl = (preferences.getString("server_url", null) ?: defaultUrl).let { url ->
        runCatching { Server.fromInput(url).url }.getOrDefault(url)
    }
        private set
    private val draftKey get() = "draft:$serverUrl"
    private val pendingKey get() = "pending:$serverUrl"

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
    fun claimDraft() {
        val text = unassignedDraft ?: return
        preferences.edit().putString(draftKey, text).remove("unassigned_draft").apply()
    }

    var draft: String
        get() = preferences.getString(draftKey, "").orEmpty()
        set(value) { preferences.edit().putString(draftKey, value).apply() }
    var muted: Boolean
        get() = preferences.getBoolean("muted", false)
        set(value) { preferences.edit().putBoolean("muted", value).apply() }

    fun server(): Server? = serverUrl.takeIf { it.isNotBlank() }?.let(Server::fromInput)

    fun saveServer(server: Server): Boolean {
        val editor = preferences.edit().putString("server_url", server.url)
        if (serverUrl != server.url) {
            // Archive the last reply from versions that predate per-server history.
            legacyAnswer()?.let { editor.putString(historyKey, encodeHistory(listOf(it))) }
            editor.removeLegacyAnswer()
        }
        if (!editor.commit()) return false
        serverUrl = server.url
        return true
    }

    var reference: ReplyReference?
        get() = preferences.getString("reply_context:$serverUrl", null)?.let { ReplyReference.read(JSONObject(it)) }
        set(value) { preferences.edit().putString("reply_context:$serverUrl", value?.json()?.toString()).apply() }

    fun pinned(): List<String> {
        val stored = preferences.getString("pins:$serverUrl", null) ?: return listOf("Service health", "GPU load")
        val items = JSONArray(stored)
        return List(items.length()) { items.getString(it) }
    }

    fun savePins(pins: List<String>) {
        require(pins.size <= 3)
        preferences.edit().putString("pins:$serverUrl", JSONArray(pins.distinct()).toString()).apply()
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

    fun savePending(request: PendingRequest): Boolean {
        if (request.serverUrl != serverUrl) return false
        return preferences.edit().putString(pendingKey, request.encode()).remove("pending").commit()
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
                if (id.matches(DorfApi.REQUEST_ID)) add(Answer(id, text, entry.opt("prompt") as? String,
                    ResultCard.read(entry.optJSONObject("card")), entry.optBoolean("speech_on_demand")))
            }
        }
    }

    private fun encodeHistory(entries: List<Answer>): String {
        val array = JSONArray()
        for (entry in entries) {
            array.put(JSONObject().put("id", entry.id).put("text", entry.text).put("prompt", entry.prompt)
                .put("card", entry.card?.json()).put("speech_on_demand", entry.speechOnDemand))
        }
        return array.toString()
    }

    private fun SharedPreferences.Editor.removeLegacyAnswer() =
        remove("answer_text").remove("answer_id").remove("answer_prompt")

    fun answer(): Answer? = recentReplies().firstOrNull()

    fun saveAnswer(answer: Answer, submittedReference: ReplyReference? = null): Boolean {
        val recent = listOf(answer) + recentReplies().filter { it.id != answer.id }.take(HISTORY_LIMIT - 1)
        val editor = preferences.edit().putString(historyKey, encodeHistory(recent))
            .removeLegacyAnswer().remove(pendingKey)
        if (answer.prompt == draft && submittedReference == reference) editor.remove(draftKey).remove("reply_context:$serverUrl")
        return editor.commit()
    }

    fun clearHistory(): Boolean = preferences.edit().remove(historyKey).remove("reply_context:$serverUrl").removeLegacyAnswer().commit()
}

private const val HISTORY_LIMIT = 20
