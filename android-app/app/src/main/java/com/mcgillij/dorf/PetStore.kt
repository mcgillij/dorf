package com.mcgillij.dorf

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject

internal class PetStore(context: Context) {
    private val defaultUrl = context.getString(R.string.default_server_url)
    private val preferences = context.getSharedPreferences("dorf", Context.MODE_PRIVATE)
    init {
        // Older versions stored an encrypted API token for this same server.
        if (preferences.contains("token") || preferences.contains("token_iv")) {
            preferences.edit().remove("token").remove("token_iv").apply()
        }
    }

    var draft: String
        get() = preferences.getString("draft", "").orEmpty()
        set(value) { preferences.edit().putString("draft", value).apply() }
    var muted: Boolean
        get() = preferences.getBoolean("muted", false)
        set(value) { preferences.edit().putBoolean("muted", value).apply() }

    val serverUrl: String get() = preferences.getString("server_url", null) ?: defaultUrl

    fun server(): Server? = serverUrl.takeIf { it.isNotBlank() }?.let(Server::fromInput)

    fun saveServer(server: Server): Boolean {
        val editor = preferences.edit().putString("server_url", server.url)
        if (serverUrl != server.url) {
            // Archive the last reply from versions that predate per-server history.
            legacyAnswer()?.let { editor.putString(historyKey, encodeHistory(listOf(it))) }
            editor.removeLegacyAnswer().remove("pending")
        }
        return editor.commit()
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
        preferences.getString("pending", null)?.let(PendingRequest::decode)
    }.getOrNull()

    fun savePending(request: PendingRequest): Boolean = preferences.edit()
        .putString("pending", request.encode())
        .commit()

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
            .removeLegacyAnswer().remove("pending")
        if (answer.prompt == draft && submittedReference == reference) editor.remove("draft").remove("reply_context:$serverUrl")
        return editor.commit()
    }

    fun clearHistory(): Boolean = preferences.edit().remove(historyKey).remove("reply_context:$serverUrl").removeLegacyAnswer().commit()
}

private const val HISTORY_LIMIT = 20
