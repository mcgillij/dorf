package com.mcgillij.dorf

import android.content.Context
import android.graphics.Bitmap
import android.net.Uri
import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class AttachmentsTest {
    private val context: Context get() = RuntimeEnvironment.getApplication()

    @Test
    fun `dimensions are bounded to the maximum edge and sample sizes stay conservative`() {
        assertEquals(1600 to 1200, AttachmentLimits.scaledDimensions(3200, 2400))
        assertEquals(1200 to 1600, AttachmentLimits.scaledDimensions(2400, 3200))
        assertEquals(400 to 300, AttachmentLimits.scaledDimensions(400, 300))
        assertEquals(0 to 0, AttachmentLimits.scaledDimensions(0, 100))
        assertEquals(1, AttachmentLimits.sampleSize(1600, 1200))
        assertEquals(2, AttachmentLimits.sampleSize(3200, 2400))
        assertEquals(4, AttachmentLimits.sampleSize(6400, 4800))
    }

    @Test
    fun `media cache files are scoped per server and expire after ttl`() {
        val media = MediaRef("media-42", "/api/media/media-42", "image", "image/png")
        val first = MediaCache.fileFor(context, "https://one.example", media)
        val second = MediaCache.fileFor(context, "https://two.example", media)
        assertTrue(first.absolutePath != second.absolutePath)
        assertTrue(first.name == "media-42.png")
        first.parentFile?.mkdirs()
        first.writeBytes("png".toByteArray())
        val now = 1_000_000L
        first.setLastModified(now)
        assertTrue(MediaCache.isFresh(first, now + MediaCache.TTL_MS))
        assertFalse(MediaCache.isFresh(first, now + MediaCache.TTL_MS + 1))
        first.delete()
    }

    @Test
    fun `processor compresses a selected image into a bounded private attachment file`() {
        val bitmap = Bitmap.createBitmap(2400, 1200, Bitmap.Config.ARGB_8888)
        bitmap.eraseColor(android.graphics.Color.RED)
        val source = File(context.cacheDir, "source.png")
        source.outputStream().use { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }
        bitmap.recycle()
        val server = "https://media.example"
        val processed = AttachmentProcessor.process(context, Uri.fromFile(source), server, "local-1")
        assertEquals("local-1", processed.localId)
        assertEquals("image/jpeg", processed.mime)
        assertEquals(1600, processed.width)
        assertEquals(800, processed.height)
        assertTrue(processed.bytes > 0L)
        assertTrue(processed.bytes <= AttachmentLimits.MAX_UPLOAD_BYTES)
        val file = File(requireNotNull(processed.path))
        assertTrue(file.isFile)
        assertTrue(file.absolutePath.startsWith(AttachmentProcessor.attachmentDir(context, server).absolutePath))
        val bounds = android.graphics.BitmapFactory.Options().apply { inJustDecodeBounds = true }
        android.graphics.BitmapFactory.decodeFile(file.absolutePath, bounds)
        assertEquals(1600, bounds.outWidth)
        assertEquals(800, bounds.outHeight)
        assertTrue(file.delete())
    }
}
