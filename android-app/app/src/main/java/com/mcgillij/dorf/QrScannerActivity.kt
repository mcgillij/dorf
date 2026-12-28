package com.mcgillij.dorf

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.ImageFormat
import android.graphics.SurfaceTexture
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.media.ImageReader
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.view.Surface
import android.view.TextureView
import android.widget.Button
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.MultiFormatReader
import com.google.zxing.NotFoundException
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.common.HybridBinarizer
import java.util.EnumMap
import java.util.concurrent.atomic.AtomicBoolean

/** Camera2 QR scanner with an image-picker fallback for phones without camera access. */
class QrScannerActivity : ComponentActivity(), TextureView.SurfaceTextureListener {
    private lateinit var preview: TextureView
    private lateinit var statusText: TextView
    private val main = Handler(Looper.getMainLooper())
    private var cameraThread: HandlerThread? = null
    private var analysisThread: HandlerThread? = null
    private var camera: CameraDevice? = null
    private var session: CameraCaptureSession? = null
    private var reader: ImageReader? = null
    private val decoded = AtomicBoolean(false)
    private val zxing by lazy {
        MultiFormatReader().apply {
            setHints(
                mapOf(
                    DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE),
                    DecodeHintType.TRY_HARDER to true,
                )
            )
        }
    }

    private val cameraPermission = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) startCameraIfReady() else setStatus(R.string.qr_permission_denied)
    }

    private val imagePicker = registerForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { uri ->
        if (uri == null) return@registerForActivityResult
        decodeImage(uri)
    }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        setContentView(R.layout.activity_qr_scanner)
        preview = findViewById(R.id.qr_preview)
        statusText = findViewById(R.id.qr_status)
        preview.surfaceTextureListener = this
        findViewById<Button>(R.id.qr_choose_image).setOnClickListener {
            runCatching {
                imagePicker.launch(arrayOf("image/*"))
            }.onFailure { setStatus(R.string.qr_image_open_failed) }
        }
        findViewById<Button>(R.id.qr_cancel).setOnClickListener { cancelScan() }
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            startCameraIfReady()
        } else {
            cameraPermission.launch(Manifest.permission.CAMERA)
        }
    }

    override fun onResume() {
        super.onResume()
        if (preview.isAvailable) startCameraIfReady()
    }

    override fun onPause() {
        closeCamera()
        super.onPause()
    }

    override fun onDestroy() {
        closeCamera()
        super.onDestroy()
    }

    private fun setStatus(res: Int) {
        if (::statusText.isInitialized) statusText.setText(res)
    }

    private fun setStatus(message: String) {
        if (::statusText.isInitialized) statusText.text = message
    }

    private fun cancelScan() {
        setResult(Activity.RESULT_CANCELED)
        finish()
    }

    private fun startCameraIfReady() {
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) return
        if (!preview.isAvailable || camera != null) return
        val texture = preview.surfaceTexture ?: return
        val manager = getSystemService(CameraManager::class.java) ?: run {
            setStatus(R.string.qr_camera_unavailable)
            return
        }
        val cameraId = runCatching {
            manager.cameraIdList.firstOrNull { id ->
                manager.getCameraCharacteristics(id).get(CameraCharacteristics.LENS_FACING) ==
                    CameraCharacteristics.LENS_FACING_BACK
            } ?: manager.cameraIdList.firstOrNull()
        }.getOrNull() ?: run {
            setStatus(R.string.qr_camera_unavailable)
            return
        }
        ensureThreads()
        val analysisHandler = Handler(analysisThread!!.looper)
        val cameraHandler = Handler(cameraThread!!.looper)
        val character = runCatching { manager.getCameraCharacteristics(cameraId) }.getOrNull()
        val sizes = runCatching {
            character?.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                ?.getOutputSizes(ImageFormat.YUV_420_888)?.toList()
        }.getOrNull().orEmpty()
        val chosen = sizes.filter { it.width in 320..1280 && it.height in 240..960 }
            .maxByOrNull { it.width * it.height }
            ?: sizes.minByOrNull { kotlin.math.abs(it.width - 640) + kotlin.math.abs(it.height - 480) }
        val width = chosen?.width ?: 640
        val height = chosen?.height ?: 480
        val imageReader = ImageReader.newInstance(width, height, ImageFormat.YUV_420_888, 2)
        reader = imageReader
        imageReader.setOnImageAvailableListener({ available ->
            val image = available.acquireLatestImage() ?: return@setOnImageAvailableListener
            try {
                if (!decoded.get()) {
                    val plane = image.planes[0]
                    val rowStride = plane.rowStride
                    val pixelStride = plane.pixelStride
                    val buffer = plane.buffer
                    if (pixelStride == 1 && rowStride >= image.width) {
                        val data = ByteArray(rowStride * image.height)
                        buffer.rewind()
                        val length = minOf(buffer.remaining(), data.size)
                        buffer.get(data, 0, length)
                        val source = PlanarYUVLuminanceSource(
                            data, rowStride, image.height, 0, 0, image.width, image.height, false,
                        )
                        analyze(source)
                    }
                }
            } catch (_: Throwable) {
                // A malformed frame should never crash scanning.
            } finally {
                image.close()
            }
        }, analysisHandler)
        preview.surfaceTexture?.setDefaultBufferSize(width, height)
        val previewSurface = Surface(texture)
        val readerSurface = imageReader.surface
        @Suppress("MissingPermission")
        try {
            manager.openCamera(cameraId, object : CameraDevice.StateCallback() {
                override fun onOpened(device: CameraDevice) {
                    if (isFinishing || isDestroyed) {
                        device.close()
                        return
                    }
                    camera = device
                    try {
                        device.createCaptureSession(
                            listOf(previewSurface, readerSurface),
                            object : CameraCaptureSession.StateCallback() {
                                override fun onConfigured(created: CameraCaptureSession) {
                                    if (camera !== device) {
                                        created.close()
                                        return
                                    }
                                    session = created
                                    val request = device.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW).apply {
                                        addTarget(previewSurface)
                                        addTarget(readerSurface)
                                        set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE)
                                    }.build()
                                    runCatching { created.setRepeatingRequest(request, null, cameraHandler) }
                                        .onFailure { setStatus(R.string.qr_camera_unavailable) }
                                }

                                override fun onConfigureFailed(created: CameraCaptureSession) {
                                    setStatus(R.string.qr_camera_unavailable)
                                }
                            },
                            cameraHandler,
                        )
                    } catch (_: Throwable) {
                        setStatus(R.string.qr_camera_unavailable)
                    }
                }

                override fun onDisconnected(device: CameraDevice) {
                    device.close()
                    if (camera === device) camera = null
                }

                override fun onError(device: CameraDevice, error: Int) {
                    device.close()
                    if (camera === device) camera = null
                    main.post { setStatus(R.string.qr_camera_unavailable) }
                }
            }, cameraHandler)
        } catch (_: Throwable) {
            setStatus(R.string.qr_camera_unavailable)
        }
    }

    private fun ensureThreads() {
        if (cameraThread == null) {
            cameraThread = HandlerThread("dorf-qr-camera").also { it.start() }
        }
        if (analysisThread == null) {
            analysisThread = HandlerThread("dorf-qr-decode").also { it.start() }
        }
    }

    private fun analyze(source: PlanarYUVLuminanceSource) {
        val text = try {
            zxing.decodeWithState(BinaryBitmap(HybridBinarizer(source))).text
        } catch (_: NotFoundException) {
            null
        } catch (_: Throwable) {
            null
        } finally {
            zxing.reset()
        }
        if (text != null) handleDecoded(text)
    }

    private fun handleDecoded(text: String) {
        val server = QrPayload.serverFromScan(text)
        if (server == null) {
            main.post { setStatus(R.string.qr_invalid_payload) }
            return
        }
        if (!decoded.compareAndSet(false, true)) return
        main.post { finishWithResult(server) }
    }

    private fun finishWithResult(server: Server) {
        if (isFinishing || isDestroyed) return
        closeCamera()
        setResult(Activity.RESULT_OK, Intent().putExtra(EXTRA_RESULT, server.url))
        finish()
    }

    private fun decodeImage(uri: android.net.Uri) {
        val bitmap = runCatching {
            contentResolver.openInputStream(uri)?.use { input ->
                BitmapFactory.decodeStream(input)
            }
        }.getOrNull()
        if (bitmap == null) {
            setStatus(R.string.qr_image_open_failed)
            return
        }
        val width = bitmap.width
        val height = bitmap.height
        val pixels = IntArray(width * height)
        bitmap.getPixels(pixels, 0, width, 0, 0, width, height)
        bitmap.recycle()
        val text = QrPayload.decodePixels(width, height, pixels)
        if (text == null) {
            setStatus(R.string.qr_not_found)
            return
        }
        val server = QrPayload.serverFromScan(text)
        if (server == null) {
            setStatus(R.string.qr_invalid_payload)
            return
        }
        finishWithResult(server)
    }

    private fun closeCamera() {
        runCatching { session?.close() }
        session = null
        runCatching { camera?.close() }
        camera = null
        runCatching { reader?.close() }
        reader = null
        cameraThread?.quitSafely()
        cameraThread = null
        analysisThread?.quitSafely()
        analysisThread = null
    }

    override fun onSurfaceTextureAvailable(surface: SurfaceTexture, width: Int, height: Int) {
        startCameraIfReady()
    }

    override fun onSurfaceTextureSizeChanged(surface: SurfaceTexture, width: Int, height: Int) = Unit

    override fun onSurfaceTextureDestroyed(surface: SurfaceTexture): Boolean {
        closeCamera()
        return true
    }

    override fun onSurfaceTextureUpdated(surface: SurfaceTexture) = Unit

    companion object {
        const val EXTRA_RESULT = "qr_result"

        fun resultFrom(data: Intent?): String? {
            val raw = data?.getStringExtra(EXTRA_RESULT) ?: return null
            return QrPayload.serverFromScan(raw)?.url
        }
    }
}
