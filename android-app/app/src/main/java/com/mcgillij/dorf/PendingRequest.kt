package com.mcgillij.dorf

import org.json.JSONObject

internal data class PendingRequest(
    val prompt: String,
    val key: String,
    val createdAt: Long,
    val id: String? = null,
    val resume: Boolean = true,
    val retryable: Boolean = true,
    val reference: ReplyReference? = null,
    val serverUrl: String? = null, // absent on upgrades from the original global queue
    val sessionId: String? = null,
    val autoRetry: Boolean = false,
    val retryAttempt: Int = 0,
) {
    val canRetry: Boolean get() = !resume && retryable

    fun expiresNow(): Boolean = System.currentTimeMillis() - createdAt !in 0 until 3_600_000L

    fun encode(): String = JSONObject()
        .put("prompt", prompt).put("key", key)
        .put("server_url", serverUrl)
        .put("created_at", createdAt).put("id", id)
        .put("context", reference?.json())
        .put("session_id", sessionId)
        .put("resume", resume).put("retryable", retryable)
        .put("auto_retry", autoRetry).put("retry_attempt", retryAttempt)
        .toString()

    companion object {
        fun decode(encoded: String): PendingRequest {
            val value = JSONObject(encoded)
            val id = if (value.isNull("id")) null else value.get("id").let {
                require(it is String && it.matches(DorfApi.REQUEST_ID))
                it
            }
            return PendingRequest(
                prompt = value.getString("prompt"), key = value.getString("key"),
                createdAt = value.getLong("created_at"), id = id,
                resume = value.getBoolean("resume"), retryable = value.getBoolean("retryable"),
                serverUrl = value.opt("server_url") as? String,
                reference = ReplyReference.read(value.optJSONObject("context")),
                sessionId = (value.opt("session_id") as? String)
                    ?.takeIf { it.matches(DorfApi.SESSION_ID) },
                autoRetry = value.optBoolean("auto_retry", false),
                retryAttempt = value.optInt("retry_attempt", 0).coerceAtLeast(0),
            )
        }
    }
}

internal data class ReplyReference(val question: String, val answer: String) {
    fun json() = JSONObject().put("question", question).put("answer", answer)
    companion object {
        fun read(value: JSONObject?) = value?.let { ReplyReference(it.getString("question"), it.getString("answer")) }
    }
}

internal data class ResultRow(val label: String, val detail: String, val attention: Boolean)

internal data class ResultCard(val kind: String, val checkedAt: Long, val rows: List<ResultRow>) {
    fun checkedTime(): String = java.text.DateFormat.getDateTimeInstance(
        java.text.DateFormat.SHORT, java.text.DateFormat.SHORT
    ).format(java.util.Date(checkedAt * 1000))

    fun json(): JSONObject {
        val items = org.json.JSONArray()
        for (row in rows) items.put(JSONObject().put("label", row.label).put("detail", row.detail).put("attention", row.attention))
        return JSONObject().put("kind", kind).put("checked_at", checkedAt).put("rows", items)
    }

    companion object {
        fun read(value: JSONObject?): ResultCard? {
            val items = value?.optJSONArray("rows") ?: return null
            val rows = buildList {
                for (i in 0 until items.length()) {
                    val item = items.optJSONObject(i) ?: continue
                    add(ResultRow(item.optString("label"), item.optString("detail"), item.optBoolean("attention")))
                }
            }
            return ResultCard(value.optString("kind"), value.optLong("checked_at"), rows)
        }
    }
}

internal data class Answer(
    val id: String, val text: String, val prompt: String? = null,
    val card: ResultCard? = null, val speechOnDemand: Boolean = false,
    val links: List<String> = emptyList(), val savedAt: Long = 0L,
) {
    fun replyText(row: ResultRow? = null): String = buildString {
        append(text)
        card?.let {
            append("\nChecked at " + java.time.Instant.ofEpochSecond(it.checkedAt))
            for (reading in row?.let(::listOf) ?: it.rows) append("\n${reading.label}: ${reading.detail}")
        }
    }

    fun reference(row: ResultRow? = null): ReplyReference {
        val question = listOfNotNull(prompt, row?.label).joinToString(" · ").ifBlank { "Dorf’s reply" }
        return ReplyReference(question.take(1000), replyText(row).take(4000))
    }
}

internal data class RequestState(
    val id: String,
    val stage: String,
    val source: String? = null,
    val queuePosition: Int? = null,
    val queueDepth: Int? = null,
    val elapsedSeconds: Double? = null,
    val queuedAt: Double? = null,
    val startedAt: Double? = null,
    val updatedAt: Double? = null,
    val finishedAt: Double? = null,
    val resultAvailable: Boolean = false,
    val resultReady: Boolean = false,
    val resultStatus: String? = null,
    val ttsStatus: String? = null,
    val cancelled: Boolean = false,
    val error: String? = null,
) {
    companion object {
        fun parse(id: String, value: JSONObject) = RequestState(
            id = id,
            stage = value.optString("stage").ifEmpty { "unknown" },
            source = value.opt("source") as? String ?: value.opt("client") as? String,
            queuePosition = value.optIntOrNull("queue_position"),
            queueDepth = value.optIntOrNull("queue_depth"),
            elapsedSeconds = value.optDoubleOrNull("elapsed_seconds"),
            queuedAt = value.optDoubleOrNull("queued_at"),
            startedAt = value.optDoubleOrNull("started_at"),
            updatedAt = value.optDoubleOrNull("updated_at"),
            finishedAt = value.optDoubleOrNull("finished_at"),
            resultAvailable = value.optBoolean("result_available", false),
            resultReady = value.optBoolean("result_ready", false),
            resultStatus = value.opt("result_status") as? String,
            ttsStatus = value.opt("tts_status") as? String,
            cancelled = value.optBoolean("cancelled", false),
            error = value.opt("error") as? String,
        )
    }
}

internal sealed interface RequestProgress {
    data class Acknowledged(val request: PendingRequest) : RequestProgress
    data class Completed(val answer: Answer) : RequestProgress
}

internal sealed interface CancelOutcome {
    data class Cancelled(val alreadyCancelled: Boolean = false) : CancelOutcome
    data class AlreadyFinished(val stage: String? = null) : CancelOutcome
    data class Unknown(val message: String = "Request expired or unknown") : CancelOutcome
}

private fun JSONObject.optIntOrNull(name: String): Int? =
    if (!has(name) || isNull(name)) null else opt(name).let { (it as? Number)?.toInt() }

private fun JSONObject.optDoubleOrNull(name: String): Double? =
    if (!has(name) || isNull(name)) null else opt(name).let { (it as? Number)?.toDouble() }
