package com.mcgillij.dorf

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.os.Looper
import android.widget.Button
import com.google.zxing.BarcodeFormat
import com.google.zxing.qrcode.QRCodeWriter
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class QrScannerTest {
    @Test
    fun `payload extraction accepts normalized https server urls and rejects unsafe input`() {
        assertEquals("https://dorf.example/dorf", QrPayload.serverFromScan("  <https://dorf.example/dorf/> \n")?.url)
        assertEquals("https://dorf.example", QrPayload.serverFromScan("\"https://dorf.example/\"")?.url)
        for (raw in listOf(
            null, "", "   ", "not a url", "http://dorf.example", "https://user@dorf.example",
            "https://dorf.example?token=x", "https://dorf.example#fragment", "ftp://dorf.example",
        )) {
            assertNull("expected rejection for $raw", QrPayload.serverFromScan(raw))
        }
    }

    @Test
    fun `zxing decodes a generated qr bitmap payload`() {
        val text = "https://scan.example/dorf"
        val matrix = QRCodeWriter().encode(text, BarcodeFormat.QR_CODE, 160, 160)
        val pixels = IntArray(matrix.width * matrix.height) { index ->
            if (matrix[index % matrix.width, index / matrix.width]) 0xFF000000.toInt() else 0xFFFFFFFF.toInt()
        }
        val decoded = QrPayload.decodePixels(matrix.width, matrix.height, pixels)
        assertEquals(text, decoded)
        assertEquals("https://scan.example/dorf", QrPayload.serverFromScan(decoded)?.url)
        assertNull(QrPayload.decodePixels(0, 0, IntArray(0)))
    }

    @Test
    fun `scanner result validation normalizes and rejects invalid extras`() {
        val valid = Intent().putExtra(QrScannerActivity.EXTRA_RESULT, "https://scan.example/path/")
        assertEquals("https://scan.example/path", QrScannerActivity.resultFrom(valid))
        val invalid = Intent().putExtra(QrScannerActivity.EXTRA_RESULT, "http://insecure.example")
        assertNull(QrScannerActivity.resultFrom(invalid))
        assertNull(QrScannerActivity.resultFrom(null))
    }

    @Test
    fun `scanner requests camera permission offers image fallback and cancels cleanly`() {
        Robolectric.buildActivity(QrScannerActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            val permission = shadowOf(activity).lastRequestedPermission
            assertNotNull(permission)
            assertTrue(permission.requestedPermissions.contains(Manifest.permission.CAMERA))
            activity.findViewById<Button>(R.id.qr_choose_image).performClick()
            val picked = shadowOf(activity).nextStartedActivityForResult
            assertNotNull(picked)
            assertEquals(Intent.ACTION_OPEN_DOCUMENT, picked.intent.action)
            activity.findViewById<Button>(R.id.qr_cancel).performClick()
            assertTrue(activity.isFinishing)
            assertEquals(Activity.RESULT_CANCELED, shadowOf(activity).resultCode)
        }
    }

    @Test
    fun `scanner handles a granted camera permission without crashing on emulator hardware`() {
        val app = RuntimeEnvironment.getApplication()
        shadowOf(app).grantPermissions(Manifest.permission.CAMERA)
        Robolectric.buildActivity(QrScannerActivity::class.java).use { controller ->
            val activity = controller.setup().get()
            shadowOf(Looper.getMainLooper()).idle()
            assertFalse(activity.isFinishing)
            activity.findViewById<Button>(R.id.qr_cancel).performClick()
            assertTrue(activity.isFinishing)
        }
    }
}
