package com.mcgillij.dorf

import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.MultiFormatReader
import com.google.zxing.NotFoundException
import com.google.zxing.RGBLuminanceSource
import com.google.zxing.common.HybridBinarizer

/** Normalize a scanned QR payload and validate it as a Dorf server URL. */
internal object QrPayload {
    private val reader by lazy {
        MultiFormatReader().apply {
            setHints(
                mapOf(
                    DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE),
                    DecodeHintType.TRY_HARDER to true,
                )
            )
        }
    }

    fun decodePixels(width: Int, height: Int, pixels: IntArray): String? {
        if (width <= 0 || height <= 0 || pixels.size < width * height) return null
        return try {
            reader.decodeWithState(
                BinaryBitmap(HybridBinarizer(RGBLuminanceSource(width, height, pixels)))
            ).text
        } catch (_: NotFoundException) {
            null
        } catch (_: Throwable) {
            null
        } finally {
            reader.reset()
        }
    }

    fun extract(raw: String?): String? {
        val text = raw?.trim().orEmpty()
        if (text.isEmpty()) return null
        // Accept a bare HTTPS URL as well as payloads wrapped in quotes or angle brackets.
        return text.trim('"', '\'', '<', '>', ' ', '\n', '\r', '\t')
            .takeIf { it.isNotEmpty() }
    }

    fun serverFromScan(raw: String?): Server? {
        val candidate = extract(raw) ?: return null
        return runCatching { Server.fromInput(candidate) }.getOrNull()
    }
}
