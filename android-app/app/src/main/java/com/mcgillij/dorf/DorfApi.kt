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
import java.util.Locale
import org.json.JSONArray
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
    message: String,
    val retryable: Boolean = true,
    val needsAccess: Boolean = false,
    val category: FailureCategory = FailureCategory.UNKNOWN,
    val code: String? = null,
    val status: Int? = null,
    val retryAfterSeconds: Int? = null,
    val details: String? = null,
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

internal data class UploadedAttachment(
    val attachmentId: String,
    val mediaId: String,
    val kind: String,
    val mime: String,
    val bytes: Long,
    val width: Int,
    val height: Int,
    val expiresAt: Long?,
    val url: String,
)

internal class DorfApi(
    internal val server: Server,
    private val openConnection: (URI) -> HttpURLConnection = {
        it.toURL().openConnection() as HttpURLConnection
    },
) {
    fun checkConnection(call: ApiCall) {
        if (json(call, "/api/pet/status").optString("status") != "ok") {
            throw ApiFailure(
                "Unexpected readiness response. Check the server URL.", false,
                category = FailureCategory.SERVER,
            )
        }
    }

    /** Fetch advertised capabilities with a conservative fallback for older servers. */
    fun capabilities(call: ApiCall): ServerCapabilities {
        call.checkActive()
        val first = try {
            mapOf("capabilities" to json(call, "/api/capabilities"))
        } catch (error: ApiFailure) {
            if (error.status == 404 || error.status == 405) {
                try {
                    mapOf("capabilities" to json(call, "/api/version"))
                } catch (versionError: ApiFailure) {
                    if (versionError.status == 404 || versionError.status == 405) {
                        return ServerCapabilities.FALLBACK
                    }
                    if (versionError.needsAccess) throw versionError
                    return ServerCapabilities.FALLBACK
                }
            } else {
                if (error.needsAccess) throw error
                return ServerCapabilities.FALLBACK
            }
        }
        return runCatching { ServerCapabilities.parse(first.getValue("capabilities")) }
            .getOrDefault(ServerCapabilities.FALLBACK)
    }

    /** Legacy plain stage endpoint used when unified stages are not advertised. */
    fun requestStage(call: ApiCall, id: String): String =
        json(call, "/api/pet/requests/$id").optString("stage")

    /** Unified request status for authenticated desktop and mobile clients. */
    fun requestState(call: ApiCall, id: String): RequestState {
        require(id.matches(REQUEST_ID))
        return RequestState.parse(id, json(call, "/api/requests/$id"))
    }

    fun cancelRequest(call: ApiCall, id: String): CancelOutcome {
        require(id.matches(REQUEST_ID))
        return request(call, "/api/pet/requests/$id/cancel", 10_000) { connection ->
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("Content-Type", "application/json")
            val bytes = "{}".toByteArray(Charsets.UTF_8)
            connection.setFixedLengthStreamingMode(bytes.size)
            connection.outputStream.use { it.write(bytes) }
            when (val status = connection.responseCode) {
                in 200..299 -> {
                    val text = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
                    val value = runCatching { JSONObject(text) }.getOrNull()
                    CancelOutcome.Cancelled(
                        alreadyCancelled = value?.optString("status") == "already_cancelled" ||
                            value?.optBoolean("already_cancelled") == true,
                    )
                }
                404 -> CancelOutcome.Unknown()
                409 -> {
                    val body = readJson(connection.errorStream)
                    CancelOutcome.AlreadyFinished(body?.optString("stage")?.ifEmpty { null })
                }
                else -> throw failure(status, connection)
            }
        }
    }

    fun advanceRequest(call: ApiCall, request: PendingRequest): RequestProgress {
        if (request.serverUrl != server.url) throw ApiFailure("Confirm the server before retrying.", false)
        if (request.expiresNow()) throw ApiFailure("The retry window expired. Choose Ask again.", false)

        val id = request.id
        if (id == null) {
            if (request.attachments.any { !it.uploaded }) {
                throw ApiFailure("Upload the attached image before sending.", false, category = FailureCategory.CLIENT)
            }
            val acknowledgedId = submit(
                call, request.prompt, request.key, request.reference, request.sessionId,
                request.attachmentIds,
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
        attachments: List<String> = emptyList(),
    ): String {
        val ids = attachments.take(MAX_ATTACHMENTS)
        if (attachments.size > MAX_ATTACHMENTS || ids.any { !it.matches(ATTACHMENT_ID) }) {
            throw ApiFailure("The server rejected the attachments for this request.", false, category = FailureCategory.CLIENT)
        }
        val body = JSONObject().put("client", "android").put("query", prompt)
            .put("context", reference?.json())
        sessionId?.takeIf { it.matches(SESSION_ID) }?.let { body.put("session_id", it) }
        if (ids.isNotEmpty()) body.put("attachments", JSONArray().also { array -> for (id in ids) array.put(id) })
        val result = json(call, "/api/process_query", body, idempotencyKey = key)
        return (result.opt("unique_id") as? String)?.takeIf { it.matches(REQUEST_ID) }
            ?: throw ApiFailure("The server returned an incomplete acknowledgement.")
    }

    /** Upload one compressed image as raw bytes; the response carries the attachment/media ids. */
    fun uploadAttachment(
        call: ApiCall,
        file: File,
        mime: String = "image/jpeg",
        fileName: String? = null,
    ): UploadedAttachment {
        if (mime !in IMAGE_MIMES) {
            throw ApiFailure("Only PNG, JPEG, WebP, or GIF images can be attached.", false, category = FailureCategory.CLIENT)
        }
        if (!file.isFile) {
            throw ApiFailure("The attached image is no longer available on this phone.", false, category = FailureCategory.CLIENT)
        }
        if (file.length() <= 0L || file.length() > MAX_UPLOAD_BYTES) {
            throw ApiFailure("The image is too large to upload.", false, category = FailureCategory.CLIENT)
        }
        return request(call, "/api/attachments", 30_000) { connection ->
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("Content-Type", mime)
            fileName?.trim()?.takeIf { it.isNotEmpty() }?.let { name ->
                val safe = buildString {
                    for (char in name) if (char.code in 32..126 && char != ';') append(char) else append('_')
                }.take(120)
                connection.setRequestProperty("X-File-Name", safe)
            }
            connection.setFixedLengthStreamingMode(file.length())
            file.inputStream().use { input ->
                connection.outputStream.use { output ->
                    val buffer = ByteArray(16 * 1024)
                    while (true) {
                        call.checkActive()
                        val count = input.read(buffer)
                        if (count < 0) break
                        output.write(buffer, 0, count)
                    }
                }
            }
            val status = connection.responseCode
            if (status !in 200..299) throw failure(status, connection)
            val text = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            val value = runCatching { JSONObject(text) }.getOrNull()
                ?: throw ApiFailure("The server returned an unreadable attachment response.", true, category = FailureCategory.SERVER)
            val attachmentId = value.optString("attachment_id")
            val mediaId = value.optString("media_id")
            if (!attachmentId.matches(ATTACHMENT_ID) || !mediaId.matches(ATTACHMENT_ID)) {
                throw ApiFailure("The server returned an incomplete attachment acknowledgement.", true)
            }
            val responseMime = value.optString("mime", mime).takeIf { it in IMAGE_MIMES } ?: mime
            val url = value.optString("url").takeIf { it.matches(MEDIA_PATH) } ?: "/api/media/$mediaId"
            val expires = if (value.has("expires_at") && !value.isNull("expires_at")) {
                value.optLong("expires_at").takeIf { it > 0 }
            } else null
            UploadedAttachment(
                attachmentId = attachmentId,
                mediaId = mediaId,
                kind = value.optString("kind", "image"),
                mime = responseMime,
                bytes = value.optLong("bytes", file.length()).coerceAtLeast(0L),
                width = value.optInt("width", 0).coerceAtLeast(0),
                height = value.optInt("height", 0).coerceAtLeast(0),
                expiresAt = expires,
                url = url,
            )
        }
    }

    /** Download an authenticated image attachment into a caller-owned file. */
    fun fetchMedia(
        call: ApiCall,
        media: MediaRef,
        destination: File,
        maxBytes: Long = MAX_MEDIA_BYTES,
        timeout: Int = 30_000,
    ): Boolean {
        if (!media.id.matches(ATTACHMENT_ID) || !media.mime.startsWith("image/")) {
            throw ApiFailure("The server returned an invalid image reference.", false, category = FailureCategory.CLIENT)
        }
        val path = media.url.takeIf { it.matches(MEDIA_PATH) && it.endsWith("/${media.id}") }
            ?: "/api/media/${media.id}"
        return request(call, path, timeout) { connection ->
            val status = connection.responseCode
            if (status == 404) {
                destination.delete()
                throw ApiFailure("This image is no longer available on the server.", false, category = FailureCategory.CLIENT, status = 404)
            }
            if (status !in 200..299) throw failure(status, connection)
            val contentType = connection.contentType?.lowercase(Locale.ROOT).orEmpty()
            if (contentType.contains('/') && !contentType.startsWith("image/")) {
                throw ApiFailure("The server returned an unexpected media response.", false, category = FailureCategory.SERVER)
            }
            val declared = connection.contentLengthLong
            if (declared > maxBytes) {
                throw ApiFailure("The image is too large to download.", false, category = FailureCategory.CLIENT)
            }
            val parent = destination.parentFile
            parent?.mkdirs()
            val staging = File(parent, destination.name + ".part")
            staging.delete()
            try {
                var total = 0L
                connection.inputStream.use { input ->
                    staging.outputStream().use { output ->
                        val buffer = ByteArray(16 * 1024)
                        while (true) {
                            call.checkActive()
                            val count = input.read(buffer)
                            if (count < 0) break
                            total += count
                            if (total > maxBytes) {
                                throw ApiFailure("The image is too large to download.", false, category = FailureCategory.CLIENT)
                            }
                            output.write(buffer, 0, count)
                        }
                    }
                }
                if (total <= 0L) throw ApiFailure("The server returned an empty image.", true, category = FailureCategory.SERVER)
                if (destination.exists()) destination.delete()
                if (!staging.renameTo(destination)) {
                    staging.copyTo(destination, overwrite = true)
                    staging.delete()
                }
                true
            } catch (error: Throwable) {
                staging.delete()
                throw error
            }
        }
    }

    fun fetchAnswer(call: ApiCall, id: String): Answer {
        val result = json(
            call, "/api/fetch_response", JSONObject().put("unique_id", id), readTimeout = 135_000
        )
        val text = result.opt("response") as? String
            ?: throw ApiFailure("The server returned an incomplete reply.")
        if (text.isBlank()) throw ApiFailure("Dorf couldn’t generate an answer.", retryable = false)
        return Answer(
            id, text, card = ResultCard.read(result.optJSONObject("card")),
            speechOnDemand = result.optBoolean("speech_on_demand"),
            links = parseLinks(result.optJSONArray("links")),
            media = MediaRef.readList(result.optJSONArray("media")),
        )
    }

    private fun parseLinks(array: JSONArray?): List<String> {
        if (array == null) return emptyList()
        val links = buildList {
            for (i in 0 until array.length()) {
                val url = (array.opt(i) as? String)?.trim().orEmpty()
                if (url.startsWith("https://", ignoreCase = true) ||
                    url.startsWith("http://", ignoreCase = true)
                ) add(url)
            }
        }
        return links.distinctBy { it.lowercase() }.take(5)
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
                    else -> throw failure(status, connection)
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
        if (status !in 200..299) throw failure(status, connection)
        val text = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
        try {
            JSONObject(text)
        } catch (_: org.json.JSONException) {
            throw ApiFailure(
                "The server returned an unreadable response.", true,
                category = FailureCategory.SERVER, details = text.take(200),
            )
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
        } catch (error: ApiFailure) {
            throw error
        } catch (error: java.net.SocketTimeoutException) {
            throw ApiFailure(
                "The request timed out. Check the connection and try again.", true,
                category = FailureCategory.TIMEOUT,
                details = error.toString(),
            )
        } catch (error: InterruptedIOException) {
            if (call.cancelled || Thread.currentThread().isInterrupted) throw InterruptedIOException()
            throw error
        } catch (error: javax.net.ssl.SSLException) {
            if (call.cancelled) throw InterruptedIOException()
            throw ApiFailure(
                "Couldn’t verify the server’s HTTPS certificate.", false,
                category = FailureCategory.TLS, details = error.toString(),
            )
        } catch (error: java.net.UnknownHostException) {
            if (call.cancelled) throw InterruptedIOException()
            throw ApiFailure(
                "The server hostname could not be resolved. Check the server URL and Tailscale DNS.", true,
                category = FailureCategory.DNS, details = error.toString(),
            )
        } catch (error: IOException) {
            if (call.cancelled || Thread.currentThread().isInterrupted) throw InterruptedIOException()
            throw ApiFailure(
                "Couldn’t reach the server. Check that Tailscale is connected.", true,
                category = FailureCategory.NETWORK, details = error.toString(),
            )
        } finally {
            call.finish(connection)
        }
    }

    private fun readErrorBody(connection: HttpURLConnection): String? {
        val stream = connection.errorStream ?: return null
        return runCatching {
            stream.bufferedReader(Charsets.UTF_8).use { reader ->
                val text = StringBuilder()
                val buffer = CharArray(1024)
                while (text.length < 4096) {
                    val count = reader.read(buffer, 0, minOf(buffer.size, 4096 - text.length))
                    if (count < 0) break
                    text.append(buffer, 0, count)
                }
                text.toString()
            }
        }.getOrNull()
    }

    private fun readJson(stream: java.io.InputStream?): JSONObject? {
        if (stream == null) return null
        return runCatching {
            val text = stream.bufferedReader(Charsets.UTF_8).use { it.readText().take(4096) }
            JSONObject(text)
        }.getOrNull()
    }

    private fun failure(status: Int, connection: HttpURLConnection): ApiFailure {
        val raw = readErrorBody(connection)
        val parsed = raw?.let { runCatching { JSONObject(it) }.getOrNull() }
        val detail = (parsed?.opt("detail") as? String)?.takeIf { it.isNotBlank() }
            ?: (parsed?.opt("message") as? String)?.takeIf { it.isNotBlank() }
        val code = parsed?.opt("code") as? String
        val retryAfter = connection.getHeaderField("Retry-After")?.trim()?.toIntOrNull()
            ?: connection.getHeaderField("retry-after")?.trim()?.toIntOrNull()
        val diagnostics = raw?.takeIf { it.isNotBlank() }
        return when (status) {
            401 -> ApiFailure(
                "Sign in to Tailscale and check the full Dorf server URL in Connection (HTTP 401).", false,
                needsAccess = true, category = FailureCategory.AUTH, code = code, status = status,
                details = diagnostics ?: detail,
            )
            403 -> ApiFailure(
                "Access denied (HTTP 403). Check that the server allows your Tailscale account.", false,
                needsAccess = true, category = FailureCategory.AUTH, code = code, status = status,
                details = diagnostics ?: detail,
            )
            409 -> ApiFailure(
                "The server rejected the request key. Choose Ask again.", false,
                category = FailureCategory.CLIENT, code = code, status = status,
                details = diagnostics ?: detail,
            )
            429 -> {
                val seconds = retryAfter ?: 15
                val message = if (code == "rate_limited") {
                    "Too many requests. Try again in $seconds seconds."
                } else {
                    "Audio is cooling down. Try Replay in $seconds seconds."
                }
                ApiFailure(
                    message, true, category = FailureCategory.RATE_LIMITED, code = code, status = status,
                    retryAfterSeconds = seconds, details = diagnostics ?: detail,
                )
            }
            503 -> when (code) {
                "worker_offline" -> ApiFailure(
                    "The reply worker is offline. Try again shortly.", true,
                    category = FailureCategory.WORKER_OFFLINE, code = code, status = status,
                    retryAfterSeconds = retryAfter, details = diagnostics ?: detail,
                )
                "queue_full" -> ApiFailure(
                    "The request queue is full. Try again shortly.", true,
                    category = FailureCategory.QUEUE_FULL, code = code, status = status,
                    retryAfterSeconds = retryAfter, details = diagnostics ?: detail,
                )
                else -> ApiFailure(
                    detail ?: "The pet API or its queue is unavailable. Check the server.", true,
                    category = FailureCategory.SERVER, code = code, status = status,
                    retryAfterSeconds = retryAfter, details = diagnostics ?: detail,
                )
            }
            504 -> ApiFailure(
                "The server timed out. Retry to recover this request.", true,
                category = FailureCategory.TIMEOUT, code = code, status = status,
                details = diagnostics ?: detail,
            )
            404 -> ApiFailure(
                "The server endpoint is missing (HTTP 404). Check the server URL and update the app.", false,
                category = FailureCategory.CLIENT, code = code, status = status,
                details = diagnostics ?: detail,
            )
            in 300..499 -> ApiFailure(
                detail ?: "The server rejected the request (HTTP $status).", false,
                category = FailureCategory.CLIENT, code = code, status = status,
                details = diagnostics ?: detail,
            )
            else -> ApiFailure(
                detail ?: "The server returned HTTP $status. Try again in a moment.", true,
                category = FailureCategory.SERVER, code = code, status = status,
                retryAfterSeconds = retryAfter, details = diagnostics ?: detail,
            )
        }
    }

    private fun failure(status: Int): ApiFailure = when (status) {
        401 -> failureFor(401)
        403 -> failureFor(403)
        409 -> failureFor(409)
        429 -> failureFor(429)
        503 -> failureFor(503)
        504 -> failureFor(504)
        404 -> failureFor(404)
        else -> failureFor(status)
    }

    private fun failureFor(status: Int): ApiFailure = when (status) {
        401 -> ApiFailure(
            "Sign in to Tailscale and check the full Dorf server URL in Connection (HTTP 401).", false,
            needsAccess = true, category = FailureCategory.AUTH, status = 401,
        )
        403 -> ApiFailure(
            "Access denied (HTTP 403). Check that the server allows your Tailscale account.", false,
            needsAccess = true, category = FailureCategory.AUTH, status = 403,
        )
        409 -> ApiFailure(
            "The server rejected the request key. Choose Ask again.", false,
            category = FailureCategory.CLIENT, status = 409,
        )
        429 -> ApiFailure(
            "Audio is cooling down. Try Replay in 15 seconds.", true,
            category = FailureCategory.RATE_LIMITED, status = 429, retryAfterSeconds = 15,
        )
        503 -> ApiFailure(
            "The pet API or its queue is unavailable. Check the server.", true,
            category = FailureCategory.SERVER, status = 503,
        )
        504 -> ApiFailure(
            "The server timed out. Retry to recover this request.", true,
            category = FailureCategory.TIMEOUT, status = 504,
        )
        404 -> ApiFailure(
            "The server endpoint is missing (HTTP 404). Check the server URL and update the app.", false,
            category = FailureCategory.CLIENT, status = 404,
        )
        in 300..499 -> ApiFailure(
            "The server rejected the request (HTTP $status).", false,
            category = FailureCategory.CLIENT, status = status,
        )
        else -> ApiFailure(
            "The server returned HTTP $status. Try again in a moment.", true,
            category = FailureCategory.SERVER, status = status,
        )
    }

    companion object {
        private val deadlines = Executors.newSingleThreadScheduledExecutor()
        val REQUEST_ID = Regex("[A-Za-z0-9_-]{1,128}")
        val SESSION_ID = Regex("[A-Za-z0-9_-]{1,128}")
        val LOCAL_ID = Regex("[A-Za-z0-9_-]{1,128}")
        val ATTACHMENT_ID = Regex("[A-Za-z0-9._-]{1,128}")
        val MEDIA_PATH = Regex("/api/media/[A-Za-z0-9._-]{1,128}")
        val IMAGE_MIMES = setOf("image/png", "image/jpeg", "image/webp", "image/gif")
        const val MAX_ATTACHMENTS = 4
        const val MAX_UPLOAD_BYTES = 8L * 1024 * 1024
        const val MAX_MEDIA_BYTES = 8L * 1024 * 1024
        private const val PENDING = 0
        private const val DONE = 1
        private const val UNAVAILABLE = 2
    }
}
