package com.mcgillij.dorf

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.media.ExifInterface
import android.net.Uri
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.InputStream
import java.util.UUID

internal object AttachmentLimits {
    const val MAX_ATTACHMENTS = 4
    const val MAX_DIMENSION = 1600
    const val JPEG_QUALITY = 82
    const val MIN_JPEG_QUALITY = 52
    const val MAX_UPLOAD_BYTES = 2_000_000
    const val MAX_SOURCE_BYTES = 30_000_000

    fun scaledDimensions(width: Int, height: Int, maxDimension: Int = MAX_DIMENSION): Pair<Int, Int> {
        if (width <= 0 || height <= 0) return 0 to 0
        val longest = maxOf(width, height)
        if (longest <= maxDimension) return width to height
        val scale = maxDimension.toDouble() / longest.toDouble()
        return (width * scale).toInt().coerceAtLeast(1) to
            (height * scale).toInt().coerceAtLeast(1)
    }

    fun sampleSize(width: Int, height: Int, maxDimension: Int = MAX_DIMENSION): Int {
        var sample = 1
        val longest = maxOf(width, height)
        while (longest / (sample * 2) >= maxDimension) sample *= 2
        return sample
    }
}

internal object AttachmentProcessor {
    fun process(context: Context, uri: Uri, serverUrl: String, localId: String? = null): PendingAttachment {
        val stream = try {
            if (uri.scheme == "file") File(uri.path ?: throw IllegalArgumentException("Missing file path.")).inputStream()
            else context.contentResolver.openInputStream(uri)
        } catch (error: Exception) {
            throw IllegalArgumentException("Could not read the selected image.", error)
        }
        val bytes = stream?.use { readBounded(it, AttachmentLimits.MAX_SOURCE_BYTES) }
            ?: throw IllegalArgumentException("Could not read the selected image.")
        if (bytes.isEmpty()) throw IllegalArgumentException("The selected image is empty.")
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
        if (bounds.outWidth <= 0 || bounds.outHeight <= 0) {
            throw IllegalArgumentException("The selected file is not a supported image.")
        }
        val sample = AttachmentLimits.sampleSize(bounds.outWidth, bounds.outHeight)
        val decoded = BitmapFactory.decodeByteArray(
            bytes, 0, bytes.size,
            BitmapFactory.Options().apply {
                inSampleSize = sample
                inPreferredConfig = Bitmap.Config.ARGB_8888
            },
        ) ?: throw IllegalArgumentException("Could not decode the selected image.")
        val source = applyOrientation(decoded, readOrientation(bytes))
        val (targetW, targetH) = AttachmentLimits.scaledDimensions(source.width, source.height)
        val scaled = if (targetW != source.width || targetH != source.height) {
            Bitmap.createScaledBitmap(source, targetW, targetH, true)
        } else {
            source
        }
        val compressed = encodeJpeg(scaled)
        if (scaled !== source && scaled !== decoded) scaled.recycle()
        if (source !== decoded) source.recycle()
        if (decoded !== scaled) decoded.recycle()
        if (compressed.isEmpty()) throw IllegalArgumentException("Could not prepare the selected image.")
        val id = localId?.takeIf { it.matches(DorfApi.LOCAL_ID) } ?: UUID.randomUUID().toString().replace("-", "")
        val file = attachmentFile(context, serverUrl, id)
        file.parentFile?.mkdirs()
        file.writeBytes(compressed)
        return PendingAttachment(
            localId = id,
            fileName = "image-$id.jpg",
            mime = "image/jpeg",
            bytes = compressed.size.toLong(),
            width = targetW,
            height = targetH,
            path = file.absolutePath,
        )
    }

    fun encodeJpeg(bitmap: Bitmap): ByteArray {
        var quality = AttachmentLimits.JPEG_QUALITY
        var best = ByteArray(0)
        while (quality >= AttachmentLimits.MIN_JPEG_QUALITY) {
            val out = ByteArrayOutputStream()
            if (!bitmap.compress(Bitmap.CompressFormat.JPEG, quality, out)) return ByteArray(0)
            best = out.toByteArray()
            if (best.size <= AttachmentLimits.MAX_UPLOAD_BYTES) return best
            quality -= 10
        }
        // Very noisy images may still be too large after quality reduction; scale them once more.
        val smaller = AttachmentLimits.scaledDimensions(
            bitmap.width, bitmap.height, maxOf(320, AttachmentLimits.MAX_DIMENSION / 2),
        )
        val resized = Bitmap.createScaledBitmap(bitmap, smaller.first.coerceAtLeast(1), smaller.second.coerceAtLeast(1), true)
        return try {
            val out = ByteArrayOutputStream()
            resized.compress(Bitmap.CompressFormat.JPEG, AttachmentLimits.MIN_JPEG_QUALITY, out)
            out.toByteArray().takeIf { it.size <= AttachmentLimits.MAX_UPLOAD_BYTES } ?: ByteArray(0)
        } finally {
            if (resized !== bitmap) resized.recycle()
        }
    }

    fun attachmentDir(context: Context, serverUrl: String): File =
        File(context.filesDir, "attachments/${serverHash(serverUrl)}")

    fun attachmentFile(context: Context, serverUrl: String, localId: String): File =
        File(attachmentDir(context, serverUrl), "$localId.jpg")

    private fun serverHash(url: String): String =
        UUID.nameUUIDFromBytes(url.toByteArray(Charsets.UTF_8)).toString()

    private fun readBounded(input: InputStream, limit: Int): ByteArray {
        val out = ByteArrayOutputStream()
        val buffer = ByteArray(16 * 1024)
        var total = 0
        while (true) {
            val count = input.read(buffer)
            if (count < 0) break
            total += count
            if (total > limit) throw IllegalArgumentException("The selected image is too large.")
            out.write(buffer, 0, count)
        }
        return out.toByteArray()
    }

    private fun readOrientation(bytes: ByteArray): Int = runCatching {
        ExifInterface(ByteArrayInputStream(bytes)).getAttributeInt(
            ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL
        )
    }.getOrDefault(ExifInterface.ORIENTATION_NORMAL)

    private fun applyOrientation(bitmap: Bitmap, orientation: Int): Bitmap {
        val matrix = Matrix()
        when (orientation) {
            ExifInterface.ORIENTATION_ROTATE_90 -> matrix.postRotate(90f)
            ExifInterface.ORIENTATION_ROTATE_180 -> matrix.postRotate(180f)
            ExifInterface.ORIENTATION_ROTATE_270 -> matrix.postRotate(270f)
            ExifInterface.ORIENTATION_FLIP_HORIZONTAL -> matrix.postScale(-1f, 1f)
            ExifInterface.ORIENTATION_FLIP_VERTICAL -> matrix.postScale(1f, -1f)
            ExifInterface.ORIENTATION_TRANSPOSE -> {
                matrix.postRotate(90f); matrix.postScale(-1f, 1f)
            }
            ExifInterface.ORIENTATION_TRANSVERSE -> {
                matrix.postRotate(270f); matrix.postScale(-1f, 1f)
            }
            else -> return flattenTransparency(bitmap)
        }
        val transformed = Bitmap.createBitmap(bitmap, 0, 0, bitmap.width, bitmap.height, matrix, true)
        return flattenTransparency(transformed)
    }

    /** JPEG has no alpha channel; flatten transparent PNG/WebP onto the app canvas color. */
    private fun flattenTransparency(bitmap: Bitmap): Bitmap {
        if (!bitmap.hasAlpha()) return bitmap
        val flattened = Bitmap.createBitmap(bitmap.width, bitmap.height, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(flattened)
        canvas.drawColor(Color.WHITE)
        canvas.drawBitmap(bitmap, 0f, 0f, null)
        return flattened
    }
}

internal object MediaCache {
    const val TTL_MS = 24L * 60L * 60L * 1000L

    fun serverHash(url: String): String =
        UUID.nameUUIDFromBytes(url.toByteArray(Charsets.UTF_8)).toString()

    fun extensionFor(mime: String): String = when (mime.lowercase()) {
        "image/png" -> "png"
        "image/webp" -> "webp"
        "image/gif" -> "gif"
        else -> "jpg"
    }

    fun fileFor(context: Context, serverUrl: String, media: MediaRef): File =
        File(mediaDir(context, serverUrl), "${media.id}.${extensionFor(media.mime)}")

    fun mediaDir(context: Context, serverUrl: String): File =
        File(context.filesDir, "media/${serverHash(serverUrl)}")

    fun isFresh(file: File, now: Long = System.currentTimeMillis()): Boolean =
        file.isFile && file.length() > 0L && now - file.lastModified() in 0..TTL_MS

    /**
     * Return a fresh cached image or fetch it through the authenticated API.
     * A 404 removes a stale cache entry and surfaces a non-retryable failure.
     */
    fun ensure(
        context: Context,
        serverUrl: String,
        api: DorfApi,
        call: ApiCall,
        media: MediaRef,
        now: Long = System.currentTimeMillis(),
    ): File {
        val file = fileFor(context, serverUrl, media)
        if (isFresh(file, now)) return file
        api.fetchMedia(call, media, file)
        file.setLastModified(now)
        return file
    }

    fun prune(context: Context, serverUrl: String, activeIds: Set<String>): Int {
        val dir = mediaDir(context, serverUrl)
        var removed = 0
        for (file in dir.listFiles().orEmpty()) {
            val id = file.name.substringBeforeLast('.')
            if (id !in activeIds && file.isFile && file.delete()) removed++
        }
        return removed
    }

    fun clearAll(context: Context): Int {
        val root = File(context.filesDir, "media")
        if (!root.exists()) return 0
        var removed = 0
        root.walkBottomUp().forEach { entry ->
            if (entry.isFile) {
                if (entry.delete()) removed++
            } else if (entry != root && entry.list()?.isEmpty() == true) {
                entry.delete()
            }
        }
        root.delete()
        return removed
    }
}

internal object AttachmentFiles {
    fun prune(context: Context, activePaths: Set<String>): Int {
        val root = File(context.filesDir, "attachments")
        if (!root.exists()) return 0
        var removed = 0
        root.walkBottomUp().forEach { entry ->
            if (entry.isFile) {
                if (File(entry.absolutePath).absolutePath !in activePaths) {
                    if (entry.delete()) removed++
                }
            } else if (entry != root && entry.list()?.isEmpty() == true) {
                entry.delete()
            }
        }
        return removed
    }

    fun clearServer(context: Context, serverUrl: String): Int {
        val dir = AttachmentProcessor.attachmentDir(context, serverUrl)
        var removed = 0
        dir.walkBottomUp().forEach { entry ->
            if (entry.isFile && entry.delete()) removed++
        }
        dir.delete()
        return removed
    }

    fun clearAll(context: Context): Int {
        val root = File(context.filesDir, "attachments")
        if (!root.exists()) return 0
        var removed = 0
        root.walkBottomUp().forEach { entry ->
            if (entry.isFile && entry.delete()) removed++
        }
        root.delete()
        return removed
    }
}
