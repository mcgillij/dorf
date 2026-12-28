package com.mcgillij.dorf

import java.io.File
import java.io.InterruptedIOException
import java.net.InetAddress
import java.nio.ByteBuffer
import java.nio.ByteOrder.LITTLE_ENDIAN
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger
import javax.net.ssl.HttpsURLConnection
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import okio.Buffer
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class DorfApiTest {
    @get:Rule val files = TemporaryFolder()

    @Test
    fun `server settings accept a private HTTPS URL without credentials`() {
        assertEquals(Server("https://pet.example/dorf"), Server.fromInput(" https://pet.example/dorf/ "))
        for (url in listOf("http://pet.example", "https://user@pet.example", "https://pet.example?key=secret")) {
            assertThrows(IllegalArgumentException::class.java) { Server.fromInput(url) }
        }
    }

    @Test
    fun `unexpected readiness body cannot pass a connection test`() {
        withServer({ Reply(200, """{"state":"idle"}""") }) { api, _ ->
            assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
        }
    }

    @Test
    fun `connection check uses the authenticated readiness endpoint`() {
        withServer({ Reply(200, """{"status":"ok"}""") }) { api, requests ->
            api.checkConnection(ApiCall())
            assertEquals(listOf(Request("GET", "/api/pet/status", null, null, "")), requests.toList())
        }
    }

    @Test
    fun `restart before acknowledgement resends the original key and prompt`() {
        val unbound = PendingRequest("Hello", "retry-key", System.currentTimeMillis(), reference = ReplyReference("Service health", "Ready"))
        val attempts = AtomicInteger()
        withServer({
            if (attempts.incrementAndGet() == 1) Reply(200, "") else Reply(200, """{"unique_id":"dorf-123"}""")
        }) { api, requests ->
            val request = unbound.copy(serverUrl = api.server.url)
            val saved = files.newFile().apply { writeText(request.encode()) }
            val lost = assertThrows(ApiFailure::class.java) { api.advanceRequest(ApiCall(), request) }
            assertTrue(lost.retryable)
            val restored = PendingRequest.decode(saved.readText())
            val progress = api.advanceRequest(ApiCall(), restored)
            assertEquals(RequestProgress.Acknowledged(request.copy(id = "dorf-123")), progress)
            assertEquals(2, requests.size)
            val (first, retry) = requests.toList()
            assertEquals(Request("POST", "/api/process_query", null, "retry-key", first.body), first)
            assertEquals("Hello", JSONObject(first.body).getString("query"))
            val body = JSONObject(first.body)
            assertEquals("android", body.getString("client"))
            assertEquals(request.reference, ReplyReference.read(body.getJSONObject("context")))
            assertFalse(body.has("session_id"))
            assertEquals(first, retry)
        }
    }

    @Test
    fun `memory session id is sent and reused across submission retries`() {
        val request = PendingRequest(
            "Hello", "retry-key", System.currentTimeMillis(),
            serverUrl = "https://pet.example", sessionId = "scope_123-abc",
        )
        val attempts = AtomicInteger()
        withServer({
            if (attempts.incrementAndGet() == 1) Reply(200, "") else Reply(200, """{"unique_id":"dorf-123"}""")
        }) { api, requests ->
            val bound = request.copy(serverUrl = api.server.url)
            val saved = files.newFile().apply { writeText(bound.encode()) }
            assertThrows(ApiFailure::class.java) { api.advanceRequest(ApiCall(), bound) }
            val restored = PendingRequest.decode(saved.readText())
            assertEquals("scope_123-abc", restored.sessionId)
            val progress = api.advanceRequest(ApiCall(), restored)
            assertEquals(RequestProgress.Acknowledged(bound.copy(id = "dorf-123")), progress)
            val bodies = requests.map { JSONObject(it.body) }
            assertEquals(2, bodies.size)
            assertEquals(listOf("scope_123-abc", "scope_123-abc"), bodies.map { it.getString("session_id") })
            assertEquals(requests[0].body, requests[1].body)
            assertEquals(requests[0].key, requests[1].key)
        }
    }

    @Test
    fun `saved requests keep valid session ids and decode invalid ones as null`() {
        val valid = PendingRequest(
            "Hello", "retry-key", System.currentTimeMillis(), sessionId = "scope_1",
        )
        assertEquals(valid, PendingRequest.decode(valid.encode()))
        val missing = JSONObject(valid.encode()).apply { remove("session_id") }.toString()
        assertEquals(null, PendingRequest.decode(missing).sessionId)
        for (invalid in listOf(123, "", "bad space", "../escape", "x".repeat(129))) {
            val corrupt = JSONObject(valid.encode()).put("session_id", invalid).toString()
            assertEquals(null, PendingRequest.decode(corrupt).sessionId)
        }
        withServer({ Reply(200, """{"unique_id":"dorf-123"}""") }) { api, requests ->
            api.submit(ApiCall(), "Hello", "retry-key", sessionId = "bad space")
            assertFalse(JSONObject(requests.single().body).has("session_id"))
        }
    }

    @Test
    fun `restart after acknowledgement fetches the saved ID only`() {
        withServer({ incoming ->
            when (incoming.path) {
                "/api/process_query" -> Reply(200, """{"unique_id":"dorf-123"}""")
                "/api/fetch_response" -> Reply(200, """{"response":"Hello!"}""")
                else -> Reply(404)
            }
        }) { api, requests ->
            val request = PendingRequest("Hello", "retry-key", System.currentTimeMillis(), serverUrl = api.server.url)
            val accepted = api.advanceRequest(ApiCall(), request) as RequestProgress.Acknowledged
            val saved = files.newFile().apply { writeText(accepted.request.encode()) }
            val progress = api.advanceRequest(ApiCall(), PendingRequest.decode(saved.readText()))
            assertEquals(RequestProgress.Completed(Answer("dorf-123", "Hello!")), progress)
            assertEquals(listOf("/api/process_query", "/api/fetch_response"), requests.map { it.path })
            val fetch = requests.last()
            assertEquals(Request("POST", "/api/fetch_response", null, null, fetch.body), fetch)
            assertEquals("dorf-123", JSONObject(fetch.body).getString("unique_id"))
        }
    }

    @Test
    fun `expired restored requests make no network calls`() {
        withServer({ Reply(200) }) { api, requests ->
            val expired = PendingRequest("Hello", "retry-key", System.currentTimeMillis() - 3_600_000, serverUrl = api.server.url)
            for (request in listOf(expired, expired.copy(id = "dorf-123"))) {
                val restored = PendingRequest.decode(request.encode())
                val failure = assertThrows(ApiFailure::class.java) { api.advanceRequest(ApiCall(), restored) }
                assertFalse(failure.retryable)
            }
            assertTrue(requests.isEmpty())
        }
    }

    @Test
    fun `restart preserves retry settings and rejects malformed saved IDs`() {
        val paused = PendingRequest("Hello", "retry-key", System.currentTimeMillis(), resume = false)
        for (request in listOf(paused, paused.copy(retryable = false))) {
            assertEquals(request, PendingRequest.decode(request.encode()))
        }
        for (invalid in listOf(123, "../escape")) {
            val corrupt = JSONObject(paused.encode()).put("id", invalid).toString()
            assertThrows(IllegalArgumentException::class.java) { PendingRequest.decode(corrupt) }
        }
    }

    @Test
    fun `malformed acknowledgements stay retryable`() {
        for (body in listOf("{}", """{"unique_id":123}""", """{"unique_id":"../escape"}""")) {
            withServer({ Reply(200, body) }) { api, _ ->
                val failure = assertThrows(ApiFailure::class.java) {
                    api.submit(ApiCall(), "Hello", "retry-key")
                }
                assertTrue(failure.retryable)
            }
        }
    }

    @Test
    fun `authentication errors are terminal and service timeouts are retryable`() {
        val cases = mapOf(401 to false, 403 to false, 409 to false, 503 to true, 504 to true)
        for ((status, retryable) in cases) {
            withServer({ Reply(status) }) { api, _ ->
                val failure = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
                assertEquals("HTTP $status", retryable, failure.retryable)
            }
        }
    }

    @Test
    fun `requests do not follow redirects`() {
        withServer({ Reply(307, headers = mapOf("Location" to "/redirected")) }) { api, requests ->
            assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
            assertEquals(listOf("/api/pet/status"), requests.map { it.path })
        }
    }

    @Test
    fun `a cancelled call never reaches the server`() {
        withServer({ Reply(200) }) { api, requests ->
            val call = ApiCall()
            call.cancel()
            assertThrows(InterruptedIOException::class.java) { api.checkConnection(call) }
            assertTrue(requests.isEmpty())
        }
    }

    @Test
    fun `pending speech is retried and the WAV is preserved byte for byte`() {
        val polls = AtomicInteger()
        val wav = pcmWav()
        val destination = files.newFile()
        withServer({
            if (polls.incrementAndGet() == 1) {
                Reply(404, headers = mapOf("X-Dorf-TTS-State" to "pending"))
            } else {
                Reply(200, wav)
            }
        }) { api, requests ->
            assertTrue(api.fetchSpeech(ApiCall(), "dorf-123", destination))
            assertArrayEquals(wav, destination.readBytes())
            assertEquals(List(2) { Request("GET", "/api/tts/dorf-123", null, null, "") }, requests.toList())
        }
    }

    @Test
    fun `terminal speech states stop polling immediately`() {
        for (state in listOf("failed", "unavailable")) {
            val destination = files.newFile()
            withServer({ Reply(404, headers = mapOf("X-Dorf-TTS-State" to state)) }) { api, requests ->
                assertFalse(api.fetchSpeech(ApiCall(), "dorf-123", destination))
                assertEquals(1, requests.size)
                assertEquals(0L, destination.length())
            }
        }
    }

    @Test
    fun `non WAV and truncated audio never become replayable`() {
        val wav = pcmWav()
        val emptyWav = ByteArray(48)
        "RIFF".toByteArray().copyInto(emptyWav)
        emptyWav[4] = 40
        "WAVE".toByteArray().copyInto(emptyWav, 8)
        val invalid = listOf(emptyWav, "<html>Proxy error</html>".repeat(5).toByteArray(), wav.copyOf(wav.size - 1))
        for (body in invalid) {
            withServer({ Reply(200, body) }) { api, requests ->
                assertFalse(api.fetchSpeech(ApiCall(), "dorf-123", files.newFile()))
                assertEquals(1, requests.size)
            }
        }
    }

    @Test
    fun `server mismatch and unsigned legacy requests never send or fetch`() {
        withServer({ Reply(500) }) { api, requests ->
            val legacy = PendingRequest("private", "key", System.currentTimeMillis())
            for (request in listOf(legacy, legacy.copy(serverUrl = api.server.url + "/different"))) {
                for (state in listOf(request, request.copy(id = "ack"))) {
                    assertThrows(ApiFailure::class.java) { api.advanceRequest(ApiCall(), state) }
                }
            }
            assertTrue(requests.isEmpty())
        }
    }

    @Test
    fun `speech cooldown ends the current poll and permits another replay`() {
        withServer({ Reply(429) }) { api, requests ->
            val error = assertThrows(ApiFailure::class.java) {
                api.fetchSpeech(ApiCall(), "cooldown", files.newFile(), onDemand = true)
            }
            assertTrue(error.retryable)
            assertTrue(error.message!!.contains("15 seconds"))
            assertEquals(listOf("/api/pet/requests/cooldown/speech"), requests.map { it.path })
        }
    }

    @Test
    fun `speech retry sleep is limited by remaining budget`() {
        withServer({ Reply(404, headers = mapOf("X-Dorf-TTS-State" to "pending")) }) { api, requests ->
            val started = System.nanoTime()
            assertFalse(api.fetchSpeech(ApiCall(), "short", files.newFile(), budgetMs = 100))
            assertTrue(System.nanoTime() - started < 900_000_000L)
            assertEquals(1, requests.size)
        }
    }

    @Test
    fun `capabilities advertise feature gates and limits with conservative fallback`() {
        val body = """{
            "api_version":"2.0","git_sha":"abc123",
            "capabilities":{
                "request_cancel":true,"unified_stages":true,"tts_on_demand":true,
                "links":true,"desktop_followup_context":true,"desktop_quick_checks":true
            },
            "limits":{"max_prompt_chars":250,"followup_question_max_chars":200,
                "followup_answer_max_chars":500},
            "pet_checks":[{"id":"Service Health","label":"Service health"},{"id":"gpu load","label":"GPU load"}]
        }""".trimIndent()
        withServer({ Reply(200, body) }) { api, requests ->
            val caps = api.capabilities(ApiCall())
            assertTrue(caps.requestCancel)
            assertTrue(caps.unifiedStages)
            assertTrue(caps.ttsOnDemand)
            assertTrue(caps.links)
            assertTrue(caps.desktopFollowup)
            assertTrue(caps.desktopQuickChecks)
            assertEquals(250, caps.maxPromptChars)
            assertEquals(200, caps.maxFollowupQuestionChars)
            assertEquals(500, caps.maxFollowupAnswerChars)
            assertEquals(listOf("service health", "gpu load"), caps.checkIds)
            assertEquals("2.0", caps.apiVersion)
            assertEquals(listOf("/api/capabilities"), requests.map { it.path })
        }
        withServer({ Reply(404) }) { api, _ ->
            val fallback = api.capabilities(ApiCall())
            assertFalse(fallback.requestCancel)
            assertFalse(fallback.unifiedStages)
            assertFalse(fallback.desktopFollowup)
            assertEquals(4000, fallback.maxPromptChars)
            assertEquals(listOf("service health", "gpu load"), fallback.checkIds)
        }
        withServer({ request ->
            if (request.path == "/api/capabilities") Reply(404)
            else Reply(200, """{"version":"1.5","capabilities":{"request_cancel":true,"unified_stages":true},"limits":{"max_prompt_chars":123}}""")
        }) { api, requests ->
            val caps = api.capabilities(ApiCall())
            assertTrue(caps.requestCancel)
            assertTrue(caps.unifiedStages)
            assertEquals(123, caps.maxPromptChars)
            assertEquals("1.5", caps.apiVersion)
            assertEquals(listOf("/api/capabilities", "/api/version"), requests.map { it.path })
        }
    }

    @Test
    fun `unified request state carries stage queue timing result and tts status`() {
        val body = """{
            "request_id":"req-1","stage":"queued","source":"android",
            "queue_position":2,"queue_depth":3,"elapsed_seconds":1.5,
            "queued_at":100.0,"updated_at":101.5,"result_available":false,
            "result_ready":false,"result_status":"pending","tts_status":"tts_queued",
            "cancelled":false
        }""".trimIndent()
        withServer({ Reply(200, body) }) { api, requests ->
            val state = api.requestState(ApiCall(), "req-1")
            assertEquals("req-1", state.id)
            assertEquals("queued", state.stage)
            assertEquals(2, state.queuePosition)
            assertEquals(3, state.queueDepth)
            assertEquals(1.5, state.elapsedSeconds)
            assertEquals("pending", state.resultStatus)
            assertEquals("tts_queued", state.ttsStatus)
            assertEquals(listOf("/api/requests/req-1"), requests.map { it.path })
        }
    }

    @Test
    fun `cancel request distinguishes accepted repeated unknown and finished outcomes`() {
        withServer({ request ->
            when (request.path) {
                "/api/pet/requests/cancel-1/cancel" -> Reply(202, """{"request_id":"cancel-1","status":"accepted","stage":"cancelled"}""")
                "/api/pet/requests/repeat/cancel" -> Reply(202, """{"request_id":"repeat","status":"already_cancelled","already_cancelled":true}""")
                "/api/pet/requests/gone/cancel" -> Reply(404, """{"detail":"Request expired or unknown"}""")
                "/api/pet/requests/done/cancel" -> Reply(409, """{"detail":"Request already completed","stage":"ready"}""")
                else -> Reply(500)
            }
        }) { api, requests ->
            assertEquals(CancelOutcome.Cancelled(false), api.cancelRequest(ApiCall(), "cancel-1"))
            assertEquals(CancelOutcome.Cancelled(true), api.cancelRequest(ApiCall(), "repeat"))
            assertTrue(api.cancelRequest(ApiCall(), "gone") is CancelOutcome.Unknown)
            assertEquals(CancelOutcome.AlreadyFinished("ready"), api.cancelRequest(ApiCall(), "done"))
            assertTrue(requests.all { it.method == "POST" })
            assertEquals(
                listOf(
                    "/api/pet/requests/cancel-1/cancel", "/api/pet/requests/repeat/cancel",
                    "/api/pet/requests/gone/cancel", "/api/pet/requests/done/cancel",
                ),
                requests.map { it.path },
            )
        }
    }

    @Test
    fun `fetch answer keeps card compatibility and filters result links`() {
        val body = """{
            "response":"Answer","speech_on_demand":true,
            "links":["https://a.example/path","ftp://bad",42,"http://b.example", "https://a.example/path"],
            "card":{"kind":"gpu","checked_at":10,"rows":[{"label":"Host","detail":"43 C","attention":false}]}
        }""".trimIndent()
        withServer({ Reply(200, body) }) { api, _ ->
            val answer = api.fetchAnswer(ApiCall(), "dorf-123")
            assertEquals(listOf("https://a.example/path", "http://b.example"), answer.links)
            assertEquals("gpu", answer.card?.kind)
            assertTrue(answer.speechOnDemand)
        }
    }

    @Test
    fun `network dns tls and timeout failures map to distinct diagnostic categories`() {
        val cases = listOf(
            Triple<java.io.IOException, FailureCategory, Boolean>(
                java.net.UnknownHostException("pet.example"), FailureCategory.DNS, true,
            ),
            Triple<java.io.IOException, FailureCategory, Boolean>(
                javax.net.ssl.SSLHandshakeException("bad certificate"), FailureCategory.TLS, false,
            ),
            Triple<java.io.IOException, FailureCategory, Boolean>(
                java.net.SocketTimeoutException("slow"), FailureCategory.TIMEOUT, true,
            ),
            Triple<java.io.IOException, FailureCategory, Boolean>(
                java.net.ConnectException("refused"), FailureCategory.NETWORK, true,
            ),
        )
        for ((thrown, category, retryable) in cases) {
            val api = DorfApi(Server.fromInput("https://pet.example")) { uri ->
                object : java.net.HttpURLConnection(uri.toURL()) {
                    override fun disconnect() = Unit
                    override fun usingProxy() = false
                    override fun connect() = throw thrown
                    override fun getResponseCode(): Int = throw thrown
                }
            }
            val failure = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
            assertEquals(category, failure.category)
            assertEquals(retryable, failure.retryable)
            assertTrue(!failure.details.isNullOrBlank())
        }
    }

    @Test
    fun `remaining HTTP statuses map to structured diagnostic categories`() {
        val cases = listOf(
            Triple(401, """{"detail":"Invalid or missing token"}""", FailureCategory.AUTH) to false,
            Triple(403, """{"detail":"Tailscale account not allowed"}""", FailureCategory.AUTH) to false,
            Triple(404, """{"detail":"Request expired or unknown"}""", FailureCategory.CLIENT) to false,
            Triple(409, """{"detail":"Idempotency-Key already used"}""", FailureCategory.CLIENT) to false,
            Triple(422, """{"detail":"Invalid query request"}""", FailureCategory.CLIENT) to false,
            Triple(504, """{"detail":"Timed out waiting for a response"}""", FailureCategory.TIMEOUT) to true,
            Triple(503, """{"detail":"Request worker unavailable","code":"worker_offline"}""", FailureCategory.WORKER_OFFLINE) to true,
            Triple(500, """{"detail":"Internal sync failure"}""", FailureCategory.SERVER) to true,
        )
        for ((input, retryable) in cases) {
            val (status, body, category) = input
            withServer({ Reply(status, body, headers = mapOf("Retry-After" to "3")) }) { api, _ ->
                val failure = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
                assertEquals(category, failure.category)
                assertEquals(status, failure.status)
                assertEquals(retryable, failure.retryable)
                assertTrue(!failure.details.isNullOrBlank())
                if (status == 503) assertEquals("worker_offline", failure.code)
            }
        }
    }

    @Test
    fun `mapped failure messages distinguish worker offline and unreadable responses`() {
        withServer({ Reply(503, """{"detail":"Request worker unavailable","code":"worker_offline"}""") }) { api, _ ->
            val failure = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
            assertTrue(failure.message!!.contains("reply worker is offline"))
        }
        withServer({ Reply(200, "<html>not json</html>") }) { api, _ ->
            val failure = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
            assertEquals(FailureCategory.SERVER, failure.category)
            assertTrue(failure.message!!.contains("unreadable response"))
            assertEquals("<html>not json</html>", failure.details)
        }
    }

    @Test
    fun `structured failures expose category code retry-after and details`() {
        withServer({
            Reply(
                503,
                """{"detail":"Request queue is full","code":"queue_full","request_id":"req-x"}""",
                headers = mapOf("Retry-After" to "7"),
            )
        }) { api, _ ->
            val error = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
            assertEquals(FailureCategory.QUEUE_FULL, error.category)
            assertEquals("queue_full", error.code)
            assertEquals(503, error.status)
            assertEquals(7, error.retryAfterSeconds)
            assertTrue(error.retryable)
            assertTrue(error.details!!.contains("queue_full"))
        }
        withServer({
            Reply(429, """{"detail":"Too many","code":"rate_limited"}""", headers = mapOf("Retry-After" to "4"))
        }) { api, _ ->
            val error = assertThrows(ApiFailure::class.java) { api.checkConnection(ApiCall()) }
            assertEquals(FailureCategory.RATE_LIMITED, error.category)
            assertEquals(4, error.retryAfterSeconds)
            assertTrue(error.message!!.contains("4 seconds"))
        }
    }


    @Test
    fun `upload attachment sends raw image bytes and parses ids`() {
        val body = """{"attachment_id":"att_1","media_id":"media_1","kind":"image","mime":"image/jpeg","bytes":5,"width":10,"height":20,"expires_at":1700000000,"url":"/api/media/media_1"}"""
        withRawServer({ Reply(200, body) }) { api, requests ->
            val file = files.newFile("photo.jpg").apply { writeBytes("abcde".toByteArray()) }
            val uploaded = api.uploadAttachment(ApiCall(), file, "image/jpeg", "photo.jpg")
            assertEquals("att_1", uploaded.attachmentId)
            assertEquals("media_1", uploaded.mediaId)
            assertEquals("image", uploaded.kind)
            assertEquals("image/jpeg", uploaded.mime)
            assertEquals(5L, uploaded.bytes)
            assertEquals(10, uploaded.width)
            assertEquals(20, uploaded.height)
            assertEquals(1700000000L, uploaded.expiresAt)
            assertEquals("/api/media/media_1", uploaded.url)
            val sent = requests.single()
            assertEquals("POST", sent.method)
            assertEquals("/api/attachments", sent.path)
            assertEquals("image/jpeg", sent.contentType)
            assertEquals("photo.jpg", sent.fileName)
            assertArrayEquals("abcde".toByteArray(), sent.body)
        }
    }

    @Test
    fun `upload attachment rejects unsupported files malformed responses and maps errors`() {
        withRawServer({ Reply(200, """{"attachment_id":"att_1","media_id":"media_1","kind":"image","mime":"image/png","bytes":1,"width":1,"height":1,"expires_at":1,"url":"/api/media/media_1"}""") }) { api, requests ->
            val file = files.newFile("photo.txt").apply { writeText("x") }
            assertFalse(runCatching { api.uploadAttachment(ApiCall(), file, "text/plain") }.getOrNull() != null)
            assertFalse(runCatching { api.uploadAttachment(ApiCall(), files.newFile("missing.jpg"), "image/jpeg") }.getOrNull() != null)
            assertTrue(requests.isEmpty())
        }
        withRawServer({ Reply(200, """{"attachment_id":"../bad","media_id":"media_1"}""") }) { api, _ ->
            val file = files.newFile("bad.jpg").apply { writeText("x") }
            val failure = assertThrows(ApiFailure::class.java) { api.uploadAttachment(ApiCall(), file, "image/jpeg") }
            assertTrue(failure.retryable)
        }
        withRawServer({ Reply(413, """{"detail":"Image too large","code":"too_large"}""") }) { api, _ ->
            val file = files.newFile("large.jpg").apply { writeText("x") }
            val failure = assertThrows(ApiFailure::class.java) { api.uploadAttachment(ApiCall(), file, "image/jpeg") }
            assertFalse(failure.retryable)
            assertEquals(413, failure.status)
            assertEquals("too_large", failure.code)
        }
        withRawServer({ Reply(503, """{"detail":"Busy","code":"worker_offline"}""") }) { api, _ ->
            val file = files.newFile("busy.jpg").apply { writeText("x") }
            val failure = assertThrows(ApiFailure::class.java) { api.uploadAttachment(ApiCall(), file, "image/jpeg") }
            assertTrue(failure.retryable)
        }
    }

    @Test
    fun `submit includes attachment ids and retries keep an identical payload`() {
        val attachments = listOf(
            PendingAttachment(localId = "local1", remoteId = "att_1", mediaId = "media_1"),
            PendingAttachment(localId = "local2", remoteId = "att_2", mediaId = "media_2"),
        )
        val request = PendingRequest(
            "Describe these", "attach-key", System.currentTimeMillis(),
            serverUrl = "https://pet.example", sessionId = "scope_1", attachments = attachments,
        )
        val attempts = AtomicInteger()
        withServer({
            if (attempts.incrementAndGet() == 1) Reply(200, "") else Reply(200, """{"unique_id":"dorf-att"}""")
        }) { api, requests ->
            val bound = request.copy(serverUrl = api.server.url)
            val saved = files.newFile().apply { writeText(bound.encode()) }
            assertThrows(ApiFailure::class.java) { api.advanceRequest(ApiCall(), bound) }
            val restored = PendingRequest.decode(saved.readText())
            assertEquals(attachments, restored.attachments)
            val progress = api.advanceRequest(ApiCall(), restored)
            assertEquals(RequestProgress.Acknowledged(bound.copy(id = "dorf-att")), progress)
            assertEquals(2, requests.size)
            val bodies = requests.map { JSONObject(it.body) }
            for (body in bodies) {
                val ids = body.getJSONArray("attachments")
                assertEquals(2, ids.length())
                assertEquals("att_1", ids.getString(0))
                assertEquals("att_2", ids.getString(1))
                assertEquals("scope_1", body.getString("session_id"))
            }
            assertEquals(requests[0].body, requests[1].body)
            assertEquals(requests[0].key, requests[1].key)
        }
    }

    @Test
    fun `unuploaded invalid and excessive attachments are rejected before submitting`() {
        withServer({ Reply(200, """{"unique_id":"dorf-1"}""") }) { api, requests ->
            val unuploaded = PendingRequest(
                "Wait", "key", System.currentTimeMillis(), serverUrl = api.server.url,
                attachments = listOf(PendingAttachment(localId = "local1")),
            )
            val failure = assertThrows(ApiFailure::class.java) { api.advanceRequest(ApiCall(), unuploaded) }
            assertFalse(failure.retryable)
            for (ids in listOf(
                listOf("att_1", "att_2", "att_3", "att_4", "att_5"),
                listOf("att 1"),
                listOf("../escape"),
            )) {
                val error = assertThrows(ApiFailure::class.java) { api.submit(ApiCall(), "Q", "key", attachments = ids) }
                assertFalse(error.retryable)
            }
            assertTrue(requests.isEmpty())
        }
    }

    @Test
    fun `fetch answer parses image media and drops invalid entries`() {
        val body = """{
            "response":"Here are images",
            "media":[
                {"id":"media_1","url":"/api/media/media_1","kind":"image","mime":"image/png","bytes":10,"width":2,"height":3},
                {"id":"../bad","url":"/api/media/bad","kind":"image","mime":"image/png"},
                {"id":"media_2","url":"https://evil.example/x","kind":"image","mime":"image/jpeg"},
                {"id":"doc_1","url":"/api/media/doc_1","kind":"file","mime":"application/pdf"}
            ]
        }""".trimIndent()
        withServer({ Reply(200, body) }) { api, _ ->
            val answer = api.fetchAnswer(ApiCall(), "dorf-123")
            assertEquals(listOf("media_1", "media_2"), answer.media.map { it.id })
            assertEquals("/api/media/media_1", answer.media[0].url)
            assertEquals("image/png", answer.media[0].mime)
            assertEquals(10L, answer.media[0].bytes)
            assertEquals(2, answer.media[0].width)
            assertEquals("/api/media/media_2", answer.media[1].url)
        }
    }

    @Test
    fun `fetch media streams image bytes and handles 404 and size limits`() {
        val bytes = "PNGDATA".toByteArray()
        withServer({ Reply(200, bytes, headers = mapOf("Content-Type" to "image/png")) }) { api, requests ->
            val file = File(files.root, "media.png")
            assertTrue(api.fetchMedia(ApiCall(), MediaRef("media_1", "/api/media/media_1", mime = "image/png"), file))
            assertArrayEquals(bytes, file.readBytes())
            assertEquals(listOf("/api/media/media_1"), requests.map { it.path })
        }
        withServer({ Reply(200, bytes, headers = mapOf("Content-Type" to "image/png")) }) { api, _ ->
            val file = File(files.root, "too-large.png")
            val failure = assertThrows(ApiFailure::class.java) {
                api.fetchMedia(ApiCall(), MediaRef("media_1", mime = "image/png"), file, maxBytes = 3)
            }
            assertFalse(failure.retryable)
            assertFalse(file.exists())
        }
        withServer({ Reply(404, """{"detail":"Not found","code":"not_found"}""") }) { api, _ ->
            val file = File(files.root, "gone.png").apply { writeText("old") }
            val failure = assertThrows(ApiFailure::class.java) {
                api.fetchMedia(ApiCall(), MediaRef("media_1", mime = "image/png"), file)
            }
            assertEquals(404, failure.status)
            assertFalse(failure.retryable)
            assertFalse(file.exists())
        }
        withServer({ Reply(200, bytes) }) { api, requests ->
            val file = File(files.root, "bad-kind.png")
            val failure = assertThrows(ApiFailure::class.java) {
                api.fetchMedia(ApiCall(), MediaRef("media_1", kind = "file", mime = "application/pdf"), file)
            }
            assertFalse(failure.retryable)
            assertTrue(requests.isEmpty())
        }
    }

    private data class RawRequest(
        val method: String,
        val path: String,
        val contentType: String?,
        val fileName: String?,
        val body: ByteArray,
    )

    private fun withRawServer(respond: (RawRequest) -> Reply, test: (DorfApi, List<RawRequest>) -> Unit) {
        MockWebServer().use { server ->
            val requests = CopyOnWriteArrayList<RawRequest>()
            server.useHttps(serverCertificates.sslSocketFactory(), false)
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    val raw = RawRequest(
                        checkNotNull(request.method),
                        checkNotNull(request.path),
                        request.getHeader("Content-Type"),
                        request.getHeader("X-File-Name"),
                        request.body.readByteArray(),
                    )
                    requests.add(raw)
                    val reply = respond(raw)
                    return MockResponse().setResponseCode(reply.status).setBody(Buffer().write(reply.body)).apply {
                        for ((name, value) in reply.headers) setHeader(name, value)
                    }
                }
            }
            server.start(InetAddress.getByName("127.0.0.1"), 0)
            val api = DorfApi(Server.fromInput("https://127.0.0.1:${server.port}")) { uri ->
                (uri.toURL().openConnection() as HttpsURLConnection).apply {
                    sslSocketFactory = clientCertificates.sslSocketFactory()
                }
            }
            test(api, requests)
        }
    }

    private data class Request(
        val method: String,
        val path: String,
        val token: String?,
        val key: String?,
        val body: String,
    )

    private data class Reply(val status: Int, val body: ByteArray, val headers: Map<String, String> = emptyMap()) {
        constructor(status: Int, body: String = "{}", headers: Map<String, String> = emptyMap()) :
            this(status, body.toByteArray(Charsets.UTF_8), headers)
    }

    private fun withServer(respond: (Request) -> Reply, test: (DorfApi, List<Request>) -> Unit) {
        MockWebServer().use { server ->
            val requests = CopyOnWriteArrayList<Request>()
            server.useHttps(serverCertificates.sslSocketFactory(), false)
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    check(request.getHeader("Tailscale-User-Login") == null)
                    val recorded = Request(
                        checkNotNull(request.method),
                        checkNotNull(request.path),
                        request.getHeader("X-Dorf-Token"),
                        request.getHeader("Idempotency-Key"),
                        request.body.readUtf8(),
                    )
                    requests.add(recorded)
                    val reply = respond(recorded)
                    return MockResponse().setResponseCode(reply.status).setBody(Buffer().write(reply.body)).apply {
                        for ((name, value) in reply.headers) setHeader(name, value)
                    }
                }
            }
            server.start(InetAddress.getByName("127.0.0.1"), 0)
            val api = DorfApi(Server.fromInput("https://127.0.0.1:${server.port}")) { uri ->
                (uri.toURL().openConnection() as HttpsURLConnection).apply {
                    sslSocketFactory = clientCertificates.sslSocketFactory()
                }
            }
            test(api, requests)
        }
    }

    companion object {
        private val certificate = HeldCertificate.Builder().addSubjectAlternativeName("127.0.0.1").build()
        private val serverCertificates = HandshakeCertificates.Builder().heldCertificate(certificate).build()
        private val clientCertificates = HandshakeCertificates.Builder().addTrustedCertificate(certificate.certificate).build()

        fun pcmWav(): ByteArray = ByteBuffer.allocate(52).order(LITTLE_ENDIAN)
            .put("RIFF".toByteArray()).putInt(44).put("WAVE".toByteArray())
            .put("fmt ".toByteArray()).putInt(16).putShort(1).putShort(1)
            .putInt(8_000).putInt(16_000).putShort(2).putShort(16)
            .put("data".toByteArray()).putInt(8).putLong(0).array()
    }
}
