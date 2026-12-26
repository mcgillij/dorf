package com.mcgillij.dorf

import java.io.File
import java.io.IOException
import java.io.InterruptedIOException
import java.io.RandomAccessFile
import java.net.HttpURLConnection
import java.net.URI
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import org.json.JSONObject

internal data class Server(val url: String) {
    companion object {
        fun fromInput(url: String): Server {
            val uri = runCatching { URI(url.trim()) }.getOrNull()
            require(
                uri != null && uri.scheme.equals("https", ignoreCase = true) &&
                    uri.host != null && uri.userInfo == null && uri.rawQuery == null &&
                    uri.rawFragment == null && (uri.port == -1 || uri.port in 1..65535)
            ) { "Enter the server’s full HTTPS URL." }
            return Server(uri.toASCIIString().trimEnd('/'))
        }
    }
}

internal class ApiFailure(
    message: String, val retryable: Boolean = true, val needsAccess: Boolean = false,
) : IOException(message)

/** Disconnect the current request when its screen or request is no longer active. */
internal class ApiCall {
    @Volatile var cancelled = false
        private set
    private var connection: HttpURLConnection? = null
    private val stopped = CountDownLatch(1)

    @Synchronized
    fun start(connection: HttpURLConnection) {
        checkActive()
        this.connection = connection
    }

    @Synchronized
    fun finish(connection: HttpURLConnection) {
        this.connection = null
        connection.disconnect()
    }

    @Synchronized
    fun cancel() {
        cancelled = true
        interrupt()
    }

    // A timeout should finish the UI's wait normally, unlike a user cancellation.
    @Synchronized
    fun interrupt() {
        stopped.countDown()
        connection?.disconnect()
    }

    fun waitForRetry(nanos: Long) {
        stopped.await(nanos, TimeUnit.NANOSECONDS)
        checkActive()
    }

    fun checkActive() {
        if (stopped.count == 0L || Thread.currentThread().isInterrupted) throw InterruptedIOException()
    }
}

internal class DorfApi(
    internal val server: Server,
    private val openConnection: (URI) -> HttpURLConnection = {
        it.toURL().openConnection() as HttpURLConnection
    },
) {
    fun checkConnection(call: ApiCall) {
        if (json(call, "/api/pet/status").optString("status") != "ok") {
            throw ApiFailure("Unexpected readiness response. Check the server URL.", false)
        }
    }

    fun requestStage(call: ApiCall, id: String): String = json(call, "/api/pet/requests/$id").optString("stage")

    fun advanceRequest(call: ApiCall, request: PendingRequest): RequestProgress {
        if (request.serverUrl != server.url) throw ApiFailure("Confirm the server before retrying.", false)
        if (request.expiresNow()) throw ApiFailure("The retry window expired. Choose Ask again.", false)

        val id = request.id
        if (id == null) {
            val acknowledgedId = submit(
                call, request.prompt, request.key, request.reference, request.sessionId
            )
            return RequestProgress.Acknowledged(request.copy(id = acknowledgedId))
        }
        return RequestProgress.Completed(fetchAnswer(call, id))
    }

    fun submit(
        call: ApiCall,
        prompt: String,
        key: String,
        reference: ReplyReference? = null,
        sessionId: String? = null,
    ): String {
        val body = JSONObject().put("client", "android").put("query", prompt)
            .put("context", reference?.json())
        sessionId?.takeIf { it.matches(SESSION_ID) }?.let { body.put("session_id", it) }
        val result = json(call, "/api/process_query", body, idempotencyKey = key)
        return (result.opt("unique_id") as? String)?.takeIf { it.matches(REQUEST_ID) }
            ?: throw ApiFailure("The server returned an incomplete acknowledgement.")
    }

    fun fetchAnswer(call: ApiCall, id: String): Answer {
        val result = json(
            call, "/api/fetch_response", JSONObject().put("unique_id", id), readTimeout = 135_000
        )
        val text = result.opt("response") as? String
            ?: throw ApiFailure("The server returned an incomplete reply.")
        if (text.isBlank()) throw ApiFailure("Dorf couldn’t generate an answer.", retryable = false)
        return Answer(id, text, card = ResultCard.read(result.optJSONObject("card")),
            speechOnDemand = result.optBoolean("speech_on_demand"))
    }

    /** Poll until the WAV is ready, then stream it into the private cache. */
    fun fetchSpeech(
        call: ApiCall, id: String, destination: File,
        onDemand: Boolean = false, budgetMs: Long = 30_000,
    ): Boolean {
        require(id.matches(REQUEST_ID))
        if (budgetMs <= 0) return false
        val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(budgetMs)
        val timeout = deadlines.schedule({ call.interrupt() }, budgetMs, TimeUnit.MILLISECONDS)
        try {
            if (onDemand) json(call, "/api/pet/requests/$id/speech", JSONObject(), remainingMs(deadline, 10_000))
            return pollSpeech(call, id, destination, deadline)
        } catch (e: IOException) {
            if (call.cancelled || deadline - System.nanoTime() > 0) throw e
            return false
        } finally {
            timeout.cancel(false)
        }
    }

    private fun remainingMs(deadline: Long, max: Int): Int =
        TimeUnit.NANOSECONDS.toMillis(deadline - System.nanoTime()).coerceIn(1, max.toLong()).toInt()

    private fun pollSpeech(call: ApiCall, id: String, destination: File, deadline: Long): Boolean {
        while (deadline - System.nanoTime() > 0) {
            val outcome = request(call, "/api/tts/$id", remainingMs(deadline, 5_000)) { connection ->
                when (val status = connection.responseCode) {
                    200 -> {
                        connection.inputStream.use { input ->
                            destination.outputStream().use { output ->
                                val buffer = ByteArray(16 * 1024)
                                var length = input.read(buffer)
                                while (length != -1) {
                                    call.checkActive()
                                    output.write(buffer, 0, length)
                                    length = input.read(buffer)
                                }
                            }
                        }
                        if (hasCompleteWavHeader(destination)) DONE else UNAVAILABLE
                    }
                    404 -> when (connection.getHeaderField("X-Dorf-TTS-State")) {
                        null, "pending" -> PENDING
                        else -> UNAVAILABLE
                    }
                    else -> throw failure(status)
                }
            }
            if (outcome != PENDING) return outcome == DONE
            call.waitForRetry(minOf(TimeUnit.MILLISECONDS.toNanos(1_250), deadline - System.nanoTime()))
        }
        return false
    }

    private fun hasCompleteWavHeader(file: File): Boolean = RandomAccessFile(file, "r").use { wav ->
        // RIFF stores the number of remaining bytes after its eight-byte prefix in little endian.
        if (wav.length() <= 44 || wav.readInt() != 0x52494646) return@use false // RIFF
        val riffSize = Integer.reverseBytes(wav.readInt()).toLong() and 0xffffffffL
        val end = riffSize + 8
        if (wav.readInt() != 0x57415645 || end !in 45..wav.length()) return@use false // WAVE
        // Metadata chunks are allowed between fmt and data. Odd chunks have one pad byte.
        var hasFormat = false
        while (wav.filePointer + 8 <= end) {
            val kind = wav.readInt()
            val size = Integer.reverseBytes(wav.readInt()).toLong() and 0xffffffffL
            val next = wav.filePointer + size
            if (next > end) return@use false
            if (kind == 0x666d7420 && size >= 16) hasFormat = true // fmt
            if (kind == 0x64617461 && size > 0 && hasFormat) return@use true // data
            wav.seek(next + size % 2)
        }
        false
    }

    private fun json(
        call: ApiCall,
        path: String,
        body: JSONObject? = null,
        readTimeout: Int = 10_000,
        idempotencyKey: String? = null,
    ): JSONObject = request(call, path, readTimeout) { connection ->
        if (body != null) {
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("Content-Type", "application/json")
            idempotencyKey?.let { connection.setRequestProperty("Idempotency-Key", it) }
            val bytes = body.toString().toByteArray(Charsets.UTF_8)
            connection.setFixedLengthStreamingMode(bytes.size)
            connection.outputStream.use { it.write(bytes) }
        }
        val status = connection.responseCode
        if (status !in 200..299) throw failure(status)
        val text = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
        try {
            JSONObject(text)
        } catch (_: org.json.JSONException) {
            throw ApiFailure("The server returned an unreadable response.")
        }
    }

    private fun <T> request(
        call: ApiCall,
        path: String,
        timeout: Int = 5_000,
        run: (HttpURLConnection) -> T,
    ): T {
        call.checkActive()
        val connection = openConnection(URI(server.url + path))
        try {
            call.start(connection)
            connection.connectTimeout = minOf(5_000, timeout)
            connection.readTimeout = timeout
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            return run(connection)
        } finally {
            call.finish(connection)
        }
    }

    private fun failure(status: Int): ApiFailure = when (status) {
        401 -> ApiFailure("Sign in to Tailscale and check the full Dorf server URL in Connection (HTTP 401).", false, needsAccess = true)
        403 -> ApiFailure("Access denied (HTTP 403). Check that the server allows your Tailscale account.", false, needsAccess = true)
        409 -> ApiFailure("The server rejected the request key. Choose Ask again.", false)
        429 -> ApiFailure("Audio is cooling down. Try Replay in 15 seconds.")
        503 -> ApiFailure("The pet API or its queue is unavailable. Check the server.")
        504 -> ApiFailure("The server timed out. Retry to recover this request.")
        in 300..499 -> ApiFailure("The server rejected the request (HTTP $status).", false)
        else -> ApiFailure("The server returned HTTP $status. Try again in a moment.")
    }

    companion object {
        private val deadlines = Executors.newSingleThreadScheduledExecutor()
        val REQUEST_ID = Regex("[A-Za-z0-9_-]{1,128}")
        val SESSION_ID = Regex("[A-Za-z0-9_-]{1,128}")
        private const val PENDING = 0
        private const val DONE = 1
        private const val UNAVAILABLE = 2
    }
}
