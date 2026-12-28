package com.mcgillij.dorf

import org.json.JSONArray
import org.json.JSONObject

internal enum class FailureCategory {
    NETWORK,
    DNS,
    TLS,
    AUTH,
    TIMEOUT,
    QUEUE_FULL,
    WORKER_OFFLINE,
    RATE_LIMITED,
    EXPIRED,
    SERVER,
    CLIENT,
    UNKNOWN,
}

internal data class PetCheck(
    val id: String,
    val label: String,
    val stage: String? = null,
)

internal data class ServerCapabilities(
    val requestCancel: Boolean = false,
    val unifiedStages: Boolean = false,
    val stageTimestamps: Boolean = false,
    val ttsOnDemand: Boolean = false,
    val links: Boolean = false,
    val desktopFollowup: Boolean = false,
    val desktopQuickChecks: Boolean = false,
    val maxPromptChars: Int = DEFAULT_PROMPT_CHARS,
    val maxFollowupQuestionChars: Int = 1000,
    val maxFollowupAnswerChars: Int = 4000,
    val checks: List<PetCheck> = DEFAULT_CHECKS,
    val apiVersion: String? = null,
    val gitSha: String? = null,
) {
    val checkIds: List<String> get() = checks.map { it.id }

    fun json(): JSONObject {
        val caps = JSONObject()
            .put("request_cancel", requestCancel)
            .put("unified_stages", unifiedStages)
            .put("stage_timestamps", stageTimestamps)
            .put("tts_on_demand", ttsOnDemand)
            .put("links", links)
            .put("desktop_followup", desktopFollowup)
            .put("desktop_quick_checks", desktopQuickChecks)
        val limits = JSONObject()
            .put("max_prompt_chars", maxPromptChars)
            .put("followup_question_max_chars", maxFollowupQuestionChars)
            .put("followup_answer_max_chars", maxFollowupAnswerChars)
        val items = JSONArray()
        for (check in checks) {
            items.put(JSONObject().put("id", check.id).put("label", check.label).put("stage", check.stage ?: ""))
        }
        return JSONObject()
            .put("capabilities", caps)
            .put("limits", limits)
            .put("pet_checks", items)
            .put("api_version", apiVersion)
            .put("git_sha", gitSha)
    }

    companion object {
        const val DEFAULT_PROMPT_CHARS = 4000
        val DEFAULT_CHECKS = listOf(
            PetCheck("service health", "Service health", "checking_services"),
            PetCheck("gpu load", "GPU load", "checking_gpu"),
        )
        val FALLBACK = ServerCapabilities(checks = DEFAULT_CHECKS)

        fun parse(root: JSONObject): ServerCapabilities {
            val caps = root.optJSONObject("capabilities") ?: JSONObject()
            val features = root.optJSONObject("features") ?: JSONObject()
            val limits = root.optJSONObject("limits") ?: JSONObject()

            fun flag(vararg names: String): Boolean {
                for (name in names) {
                    for (source in listOf(caps, features, root)) {
                        if (source.has(name)) return truthy(source.opt(name))
                    }
                }
                return false
            }

            fun flagExplicit(vararg names: String): Boolean? {
                for (name in names) {
                    for (source in listOf(caps, features, root)) {
                        if (source.has(name)) return truthy(source.opt(name))
                    }
                }
                return null
            }

            fun limit(name: String, fallback: Int): Int {
                val value = limits.opt(name) ?: caps.opt(name) ?: root.opt(name)
                return (value as? Number)?.toInt()?.takeIf { it > 0 } ?: fallback
            }

            val checks = parseChecks(root, caps, features) ?: DEFAULT_CHECKS
            val links = flag("links", "result_links", "response_links", "tool_links", "mobile_links")
            return ServerCapabilities(
                requestCancel = flag("request_cancel", "cancel"),
                unifiedStages = flag("unified_stages", "request_state", "unified_request_state"),
                stageTimestamps = flag("stage_timestamps", "timestamps") || flag("unified_stages"),
                ttsOnDemand = flag("tts_on_demand", "speech_on_demand", "desktop_speech_on_demand"),
                links = links,
                desktopFollowup = flag(
                    "desktop_followup_context", "desktop_followup", "desktop_follow_up",
                    "desktop_context", "followup_context", "follow_up_context",
                ),
                desktopQuickChecks = flag(
                    "desktop_quick_checks", "desktop_quick_check", "desktop_checks", "quick_checks",
                ),
                maxPromptChars = limit("max_prompt_chars", DEFAULT_PROMPT_CHARS),
                maxFollowupQuestionChars = limit("followup_question_max_chars", 1000),
                maxFollowupAnswerChars = limit("followup_answer_max_chars", 4000),
                checks = checks,
                apiVersion = (root.opt("api_version") as? String) ?: (root.opt("version") as? String),
                gitSha = root.opt("git_sha") as? String,
            )
        }

        fun parseVersion(root: JSONObject): ServerCapabilities = parse(root)

        fun parseCached(encoded: String?): ServerCapabilities? {
            if (encoded.isNullOrBlank()) return null
            return runCatching { parse(JSONObject(encoded)) }.getOrNull()
        }

        private fun truthy(value: Any?): Boolean = when (value) {
            is Boolean -> value
            is Number -> value.toInt() != 0
            is String -> value.equals("true", ignoreCase = true) || value == "1"
            else -> false
        }

        private fun parseChecks(root: JSONObject, caps: JSONObject, features: JSONObject): List<PetCheck>? {
            val array: JSONArray = listOf("pet_checks", "checks", "quick_checks").firstNotNullOfOrNull { key ->
                root.optJSONArray(key) ?: caps.optJSONArray(key) ?: features.optJSONArray(key)
            } ?: return null
            val checks = buildList {
                for (i in 0 until array.length()) {
                    when (val item = array.opt(i)) {
                        is JSONObject -> {
                            val id = item.optString("id").trim()
                            val label = item.optString("label").trim().ifEmpty { id }
                            if (id.isNotEmpty()) add(PetCheck(id.lowercase(), label, item.optString("stage").ifEmpty { null }))
                        }
                        is String -> {
                            val label = item.trim()
                            if (label.isNotEmpty()) add(PetCheck(label.lowercase(), label))
                        }
                    }
                }
            }
            return checks.takeIf { it.isNotEmpty() }
        }
    }
}
