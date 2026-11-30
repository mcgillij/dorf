package com.mcgillij.dorf

import org.json.JSONObject

internal data class PendingRequest(
    val prompt: String,
    val key: String,
    val createdAt: Long,
    val id: String? = null,
    val resume: Boolean = true,
    val retryable: Boolean = true,
) {
    fun expiresNow(): Boolean = System.currentTimeMillis() - createdAt !in 0 until 3_600_000L

    fun encode(): String = JSONObject()
        .put("prompt", prompt).put("key", key)
        .put("created_at", createdAt).put("id", id)
        .put("resume", resume).put("retryable", retryable)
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
            )
        }
    }
}

internal data class Answer(val id: String, val text: String)

internal sealed interface RequestProgress {
    data class Acknowledged(val request: PendingRequest) : RequestProgress
    data class Completed(val answer: Answer) : RequestProgress
}
