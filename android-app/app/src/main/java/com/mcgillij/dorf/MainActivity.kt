package com.mcgillij.dorf

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.UiModeManager
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ShortcutInfo
import android.content.pm.ShortcutManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.Icon
import android.net.ConnectivityManager
import android.net.Network
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.text.Editable
import android.text.InputFilter
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextWatcher
import android.text.format.Formatter
import android.text.method.LinkMovementMethod
import android.text.style.ClickableSpan
import android.text.style.StyleSpan
import android.text.style.TypefaceSpan
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.HorizontalScrollView
import android.widget.SeekBar
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.FileProvider
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import java.io.File
import java.io.InterruptedIOException
import java.text.DateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.Executors

internal class DorfAudioViewModel : ViewModel() {
    var audio: PetAudio? = null
}

class MainActivity : ComponentActivity() {
    private val main = Handler(Looper.getMainLooper())
    private val workers = Executors.newFixedThreadPool(4)
    private lateinit var store: PetStore
    private lateinit var audio: PetAudio
    private lateinit var audioModel: DorfAudioViewModel
    private lateinit var prompt: EditText
    private lateinit var promptCounter: TextView
    private lateinit var promptAction: Button
    private lateinit var status: TextView
    private lateinit var answerView: TextView
    private lateinit var send: Button
    private lateinit var retry: Button
    private lateinit var replay: Button
    private lateinit var answerPanel: View
    private lateinit var answeredPrompt: TextView
    private lateinit var stopWaiting: Button
    private lateinit var cancelRequestButton: Button
    private lateinit var stop: Button
    private lateinit var pet: ImageView
    private lateinit var offlineBanner: TextView
    private lateinit var copyStatus: Button
    private lateinit var managePinsButton: Button
    private lateinit var answerLinks: LinearLayout
    private lateinit var copyCodeButton: Button
    private lateinit var dictate: Button
    private lateinit var playbackControls: View
    private lateinit var playPause: Button
    private lateinit var speedButton: Button
    private lateinit var playbackTime: TextView
    private lateinit var seekBar: SeekBar
    private lateinit var undoDelete: Button
    private lateinit var attachmentsStrip: View
    private lateinit var attachmentsRow: LinearLayout
    private lateinit var answerMedia: LinearLayout
    private lateinit var threadTitle: Button
    private lateinit var timeline: LinearLayout
    private lateinit var outboxSection: View
    private lateinit var outboxCount: TextView
    private lateinit var outboxItems: LinearLayout
    private val sprites by lazy {
        listOf(R.drawable.dorf, R.drawable.dorf_thinking, R.drawable.dorf_talking).map { sprite ->
            BitmapFactory.decodeResource(
                resources, sprite, BitmapFactory.Options().apply { inSampleSize = 2 },
            )
        }
    }
    private var visible = false
    private var server: Server? = null
    private var restoreFailed = false
    private var pending: PendingRequest? = null
    private var answer: Answer? = null
    private var requestCall: ApiCall? = null
    private var audioCall: ApiCall? = null
    private var stageCall: ApiCall? = null
    private var settingsCall: ApiCall? = null
    private var capabilitiesCall: ApiCall? = null
    private var cancelCall: ApiCall? = null
    private var settingsDialog: AlertDialog? = null
    private var capabilities = ServerCapabilities.FALLBACK
    private var maxPromptChars = ServerCapabilities.DEFAULT_PROMPT_CHARS
    private var lastFailure: ApiFailure? = null
    private var lastFailureDetails = ""
    private var statusIsError = false
    private var lastRequestState: RequestState? = null
    private var renderedAnswerKey: String? = null
    private var renderedLinksKey: String? = null
    private var stageAttempt = 0
    private var stageDelayMs = 2_000L
    private var animationRunning = false
    private var online: Boolean? = null
    private var connectivityCallback: ConnectivityManager.NetworkCallback? = null
    private var retryRunnable: Runnable? = null
    private var muted = false
    private var playWhenReady = false
    private var reference: ReplyReference? = null
    private var pins = emptyList<String>()
    private var renderedCard: ResultCard? = null
    private var frame = 0
    private var displayedSprite = -1
    private var lastPetDescription: String? = null
    private var seeking = false
    private var askedNotificationPermission = false
    private var localDataDialog: AlertDialog? = null
    private var lastDeletedReply: Answer? = null
    private var lastDeletedIndex = 0
    private var undoDeleteRunnable: Runnable? = null
    private var speechRecognizer: SpeechRecognizer? = null
    private var inAppListening = false
    private var dictationBase = ""
    private var draftAttachments: List<PendingAttachment> = emptyList()
    private var renderedAttachmentsKey: String? = null
    private var renderedAnswerMediaKey: String? = null
    private var renderedTimelineKey: String? = null
    private var renderedOutboxKey: String? = null
    private val mediaFiles = mutableMapOf<String, File>()
    private val mediaMissing = mutableSetOf<String>()
    private val mediaLoading = mutableSetOf<String>()
    private val mediaWaiters = mutableMapOf<String, MutableList<(File?) -> Unit>>()
    private val mediaCalls = mutableMapOf<String, ApiCall>()
    private var pendingCameraFile: File? = null
    private var pendingSaveMedia: File? = null
    private var pendingQrTargetDialog = false
    internal var canUseInAppDictation: () -> Boolean = {
        SpeechRecognizer.isRecognitionAvailable(this)
    }

    private var draftDirty = false
    private val writeDraft = Runnable { flushDraft() }
    private var undoSnapshot: String? = null
    private var internalEdit = false
    private val clearUndoTimeout = Runnable {
        undoSnapshot = null
        render()
    }

    private fun flushDraft() {
        main.removeCallbacks(writeDraft)
        // A reply saved during rotation may already have consumed this draft.
        if (!draftDirty) return
        val draft = prompt.text.toString()
        if (draft != store.draft) store.draft = draft
        draftDirty = false
    }

    private data class StageUpdate(val state: RequestState)

    internal fun stageProgressLabel(state: RequestState): String {
        if (state.cancelled || state.stage == "cancelled") return getString(R.string.cancelled)
        if (state.stage == "failed") return state.error?.takeIf { it.isNotBlank() } ?: getString(R.string.failed)
        val base = when {
            state.stage == "queued" && state.queuePosition != null && state.queueDepth != null ->
                getString(R.string.progress_queued, state.queuePosition, state.queueDepth)
            state.stage == "queued" && state.queueDepth != null ->
                getString(R.string.progress_queued_depth, state.queueDepth)
            else -> when (state.stage) {
                "queued" -> getString(R.string.queued)
                "working" -> getString(R.string.working)
                "checking_services" -> getString(R.string.checking_services)
                "checking_gpu" -> getString(R.string.checking_gpu)
                "generating" -> getString(R.string.generating)
                "ready" -> getString(R.string.ready)
                else -> getString(R.string.working)
            }
        }
        val active = state.stage !in setOf("ready", "failed", "cancelled")
        val withElapsed = state.elapsedSeconds?.takeIf { active }?.let {
            getString(R.string.progress_elapsed, base, it)
        } ?: base
        val tts = when (state.ttsStatus) {
            "tts_queued", "tts_generating" -> getString(R.string.progress_tts)
            "tts_ready" -> getString(R.string.progress_tts_ready)
            else -> ""
        }
        return if (tts.isEmpty()) withElapsed else getString(R.string.progress_suffix, withElapsed, tts)
    }

    private val stagePoll = object : Runnable {
        override fun run() {
            if (!visible) return
            val connection = server
            val request = pending
            val id = request?.id
            val waiting = requestCall
            if (connection == null || request?.serverUrl != connection.url || id == null ||
                waiting == null || stageCall != null || saving) return
            val call = ApiCall()
            stageCall = call
            val unified = capabilities.unifiedStages
            runIo(call, {
                val api = DorfApi(connection)
                if (unified) {
                    StageUpdate(api.requestState(call, id))
                } else {
                    val stage = api.requestStage(call, id)
                    StageUpdate(RequestState(id, stage.ifEmpty { "unknown" }))
                }
            }) { result ->
                if (stageCall === call) stageCall = null
                if (requestCall !== waiting) return@runIo
                result.fold(
                    onSuccess = { update ->
                        stageAttempt = 0
                        stageDelayMs = 2_000L
                        lastRequestState = update.state
                        if (!statusIsError) setProgress(stageProgressLabel(update.state))
                        if (update.state.stage !in setOf("ready", "failed", "cancelled")) {
                            scheduleStagePoll(stageDelayMs)
                        }
                    },
                    onFailure = { error ->
                        if (error is InterruptedIOException) return@runIo
                        stageAttempt++
                        var delay = minOf(2_000L shl minOf(stageAttempt, 3), 8_000L)
                        (error as? ApiFailure)?.retryAfterSeconds?.let { seconds ->
                            delay = maxOf(delay, seconds * 1_000L).coerceAtMost(30_000L)
                        }
                        stageDelayMs = delay
                        scheduleStagePoll(delay)
                    },
                )
            }
        }
    }

    private fun scheduleStagePoll(delayMs: Long = stageDelayMs) {
        main.removeCallbacks(stagePoll)
        if (!visible) return
        main.postDelayed(stagePoll, delayMs)
    }

    private val animate = object : Runnable {
        override fun run() {
            if (!visible || (audio.active == false && requestCall == null)) {
                animationRunning = false
                return
            }
            val activeSprite = when {
                audio.active -> 2
                requestCall != null -> 1
                else -> 0
            }
            val nextSprite = if (activeSprite == 0) 0 else if (frame++ % 2 == 0) activeSprite else 0
            if (displayedSprite != nextSprite) {
                pet.setImageBitmap(sprites[nextSprite])
                displayedSprite = nextSprite
            }
            if (activeSprite != 0) main.postDelayed(this, 200) else animationRunning = false
        }
    }

    private val playbackProgress = object : Runnable {
        override fun run() {
            if (!::playbackControls.isInitialized) return
            updatePlaybackControls()
            if (audio.active && visible) main.postDelayed(this, 250)
        }
    }

    private fun updateAnimation() {
        if (!visible) return
        val talking = audio.active
        val thinking = requestCall != null
        val sprite = when {
            talking -> 2
            thinking -> 1
            else -> 0
        }
        val description = getString(
            when (sprite) {
                2 -> R.string.pet_talking
                1 -> R.string.pet_thinking
                else -> R.string.pet_idle
            }
        )
        if (pet.contentDescription?.toString() != description) {
            pet.contentDescription = description
            if (lastPetDescription != null && visible) pet.announceForAccessibility(description)
            lastPetDescription = description
        }
        if (sprite == 0) {
            main.removeCallbacks(animate)
            animationRunning = false
            if (displayedSprite != 0) {
                pet.setImageBitmap(sprites[0])
                displayedSprite = 0
            }
        } else if (!animationRunning) {
            animationRunning = true
            main.removeCallbacks(animate)
            frame = 0
            main.post(animate)
        }
    }

    private val pickImageLauncher = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) processAttachmentUri(uri)
    }
    private val takePictureLauncher = registerForActivityResult(ActivityResultContracts.TakePicture()) { saved ->
        handleCameraCaptureResult(saved)
    }
    private val cameraPermissionLauncher = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) launchCameraCapture() else setError(getString(R.string.camera_permission), null)
    }
    private val microphonePermissionLauncher = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) {
            startInAppDictation()
        } else {
            setError(getString(R.string.dictation_permission), null)
            startExternalDictation(permissionFallback = true)
        }
    }
    private val notificationPermissionLauncher = registerForActivityResult(ActivityResultContracts.RequestPermission()) { _ -> }
    private val externalDictationLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        handleExternalDictationResult(result.resultCode, result.data)
    }
    private val exportDataLauncher = registerForActivityResult(ActivityResultContracts.CreateDocument("application/json")) { uri ->
        if (uri != null) performExport(uri)
    }
    private val importDataLauncher = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) performImport(uri)
    }
    private val qrScanLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK) handleScannedServer(QrScannerActivity.resultFrom(result.data), result.data?.getStringExtra(QrScannerActivity.EXTRA_RESULT))
    }
    private val saveMediaLauncher = registerForActivityResult(ActivityResultContracts.CreateDocument("image/*")) { uri ->
        val source = pendingSaveMedia
        pendingSaveMedia = null
        if (uri != null && source != null) {
            val saved = runCatching {
                contentResolver.openOutputStream(uri, "w")?.use { output -> source.inputStream().use { it.copyTo(output) } }
                    ?: error("no stream")
            }.isSuccess
            if (saved) Toast.makeText(this, R.string.media_saved, Toast.LENGTH_SHORT).show()
            else setError(getString(R.string.media_save_failed), null)
        }
    }

    override fun attachBaseContext(newBase: Context) {
        super.attachBaseContext(AppearanceMode.wrap(newBase))
    }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        setContentView(R.layout.activity_main)
        applyInsets()
        ReplyNotifier.cancelAll(this)
        ReplyMonitorService.stop(this)
        store = PetStore(this)
        server = try {
            store.server()
        } catch (_: Exception) {
            restoreFailed = true
            null
        }
        pending = restoredPending()
        answer = store.answer()
        reference = store.reference
        muted = store.muted
        server?.let { connection ->
            store.capabilities(connection.url)?.let { cached ->
                capabilities = cached
                maxPromptChars = cached.maxPromptChars.coerceIn(1, 20_000)
            }
        }
        prompt = findViewById(R.id.prompt)
        promptCounter = findViewById(R.id.prompt_counter)
        promptAction = findViewById(R.id.prompt_action)
        status = findViewById(R.id.status)
        answerView = findViewById(R.id.answer)
        answerView.movementMethod = LinkMovementMethod.getInstance()
        send = findViewById(R.id.send)
        retry = findViewById(R.id.retry)
        replay = findViewById(R.id.replay)
        val readAloud = findViewById<Switch>(R.id.read_aloud)
        answerPanel = findViewById(R.id.answer_panel)
        answeredPrompt = findViewById(R.id.answered_prompt)
        stopWaiting = findViewById(R.id.stop_waiting)
        cancelRequestButton = findViewById(R.id.cancel_request)
        stop = findViewById(R.id.stop)
        pet = findViewById(R.id.pet)
        offlineBanner = findViewById(R.id.offline_banner)
        copyStatus = findViewById(R.id.copy_status)
        managePinsButton = findViewById(R.id.manage_pins)
        answerLinks = findViewById(R.id.answer_links)
        copyCodeButton = findViewById(R.id.copy_code)
        dictate = findViewById(R.id.dictate)
        playbackControls = findViewById(R.id.playback_controls)
        playPause = findViewById(R.id.play_pause)
        speedButton = findViewById(R.id.speed)
        playbackTime = findViewById(R.id.playback_time)
        seekBar = findViewById(R.id.seek)
        undoDelete = findViewById(R.id.undo_delete)
        attachmentsStrip = findViewById(R.id.attachment_strip)
        attachmentsRow = findViewById(R.id.attachments)
        answerMedia = findViewById(R.id.answer_media)
        threadTitle = findViewById(R.id.thread_title)
        timeline = findViewById(R.id.thread_timeline)
        outboxSection = findViewById(R.id.outbox_section)
        outboxCount = findViewById(R.id.outbox_count)
        outboxItems = findViewById(R.id.outbox_items)
        draftAttachments = store.draftAttachments()
        audioModel = ViewModelProvider(this)[DorfAudioViewModel::class.java]
        audio = audioModel.audio?.also {
            it.setCallbacks(::render, ::onAudioPlaybackError)
        } ?: PetAudio(this, ::render, ::onAudioPlaybackError).also {
            audioModel.audio = it
        }
        // Android's default EditText restoration is not scoped to the saved server.
        prompt.isSaveEnabled = false
        prompt.filters = arrayOf(InputFilter.LengthFilter(maxPromptChars))
        prompt.setText(store.draft)
        prompt.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(value: Editable?) {
                if (!internalEdit && undoSnapshot != null) {
                    undoSnapshot = null
                    main.removeCallbacks(clearUndoTimeout)
                }
                draftDirty = true
                main.removeCallbacks(writeDraft)
                main.postDelayed(writeDraft, 300)
                render()
            }
        })
        prompt.setOnEditorActionListener { _, actionId, _ ->
            if (actionId != EditorInfo.IME_ACTION_SEND) return@setOnEditorActionListener false
            if (send.isEnabled) send.performClick()
            true
        }
        promptAction.setOnClickListener {
            if (undoSnapshot != null) restoreUndo() else clearPrompt()
        }
        findViewById<Button>(R.id.settings).setOnClickListener { showSettings() }
        findViewById<Button>(R.id.about).setOnClickListener { showAbout() }
        findViewById<Button>(R.id.local_data).setOnClickListener { showLocalData() }
        dictate.setOnClickListener { dictatePrompt() }
        findViewById<Button>(R.id.attach_image).setOnClickListener { attachImageFromPicker() }
        findViewById<Button>(R.id.camera_image).setOnClickListener { requestCameraCapture() }
        threadTitle.setOnClickListener { showThreadsDialog() }
        findViewById<Button>(R.id.thread_new).setOnClickListener { createNewThread() }
        findViewById<Button>(R.id.thread_menu).setOnClickListener { showThreadMenu() }
        playPause.setOnClickListener { handlePlayPause() }
        speedButton.setOnClickListener { cyclePlaybackSpeed() }
        undoDelete.setOnClickListener { undoDeleteReply() }
        seekBar.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(bar: SeekBar?, progress: Int, fromUser: Boolean) {
                if (fromUser && ::playbackTime.isInitialized) {
                    playbackTime.text = getString(
                        R.string.playback_time, formatClipTime(progress), formatClipTime(audio.durationMs)
                    )
                }
            }

            override fun onStartTrackingTouch(bar: SeekBar?) {
                seeking = true
            }

            override fun onStopTrackingTouch(bar: SeekBar?) {
                seeking = false
                bar?.progress?.let(audio::seekTo)
            }
        })
        send.setOnClickListener {
            val request = pending
            if (request?.canRetry == true && request.prompt == prompt.text.toString() && request.reference == reference) {
                submitFromScreen(request.copy(resume = true))
            } else {
                sendNewPrompt()
            }
        }
        retry.setOnClickListener {
            val request = pending ?: return@setOnClickListener
            if (request.prompt == prompt.text.toString() && request.reference == reference) sendNewPrompt()
            else submitFromScreen(request.copy(resume = true))
        }
        readAloud.isChecked = !muted
        readAloud.setOnCheckedChangeListener { _, checked ->
            muted = !checked
            store.muted = muted
            if (muted) stopSpeech() else render()
        }
        stopWaiting.setOnClickListener { pauseWaiting() }
        cancelRequestButton.setOnClickListener { cancelServerRequest() }
        copyStatus.setOnClickListener { copyDiagnostics() }
        managePinsButton.setOnClickListener { showManagePins() }
        copyCodeButton.setOnClickListener { copyCode() }
        stop.setOnClickListener { stopSpeech() }
        replay.setOnClickListener { answer?.let(::playReply) }
        findViewById<Button>(R.id.copy).setOnClickListener { answer?.let { copyReply(it.replyText()) } }
        findViewById<Button>(R.id.history).setOnClickListener {
            ReplyHistoryDialog().show(fragmentManager, ReplyHistoryDialog.LIST)
        }
        findViewById<Button>(R.id.remove_reference).setOnClickListener { setReference(null) }
        findViewById<Button>(R.id.follow_up).setOnClickListener { answer?.let { followUp(it) } }
        findViewById<Button>(R.id.pin_question).setOnClickListener { answer?.prompt?.let(::togglePin) }
        answeredPrompt.setOnClickListener { toggleExpanded(answeredPrompt) }
        findViewById<TextView>(R.id.reference_label).setOnClickListener {
            toggleExpanded(findViewById(R.id.reference_label))
        }
        refreshPins()
        val initialStatus = when {
            restoreFailed -> getString(R.string.restore_failed)
            server == null -> getString(R.string.setup)
            pending?.canRetry == true && pending?.id != null -> getString(R.string.waiting_paused)
            pending?.canRetry == true -> getString(R.string.request_paused)
            pending?.resume == false -> getString(R.string.request_failed)
            else -> ""
        }
        setStatus(initialStatus)
        render()
        server?.let { connection ->
            if (store.capabilities(connection.url) == null) loadCapabilities(connection)
        }
        state?.getString(CAMERA_FILE)?.let { pendingCameraFile = File(it) }
        if (state == null) handleIntent(intent)
        state?.getString(CONNECTION_URL)?.let { showSettings(it) } ?: offerLegacyDraft()
    }

    private fun onAudioPlaybackError() {
        if (::status.isInitialized) setError(getString(R.string.audio_play_failed), null)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        ReplyNotifier.cancelAll(this)
        ReplyMonitorService.stop(this)
        handleIntent(intent)
    }

    override fun onStart() {
        super.onStart()
        visible = true
        ReplyNotifier.cancelAll(this)
        ReplyMonitorService.stop(this)
        registerConnectivity()
        render()
        server?.let { connection ->
            if (store.capabilities(connection.url) == null && capabilitiesCall == null) {
                loadCapabilities(connection)
            }
        }
        if (writesInFlight > 0) {
            // A previous instance may still be saving the acknowledgement or reply.
            persist({ true }) { reloadRequest() }
        } else {
            reloadRequest()
        }
    }

    private fun offerLegacyDraft() {
        val text = store.unassignedDraft ?: return
        val connection = server ?: return
        if (text.isBlank() || prompt.text.isNotEmpty() || settingsDialog != null) return
        AlertDialog.Builder(this)
            .setTitle(R.string.restore_draft_title)
            .setMessage(getString(R.string.restore_draft_message, connection.url, text))
            .setPositiveButton(android.R.string.ok) { _, _ ->
                if (visible && server == connection && prompt.text.isEmpty()) {
                    store.claimDraft()
                    prompt.setText(store.draft)
                }
            }
            .setNegativeButton(android.R.string.cancel, null).show()
    }

    private fun restoredPending() = store.pending()?.let {
        if (it.expiresNow()) it.copy(resume = false, retryable = false) else it
    }

    private fun reloadRequest() {
        if (!draftDirty && store.draft != prompt.text.toString()) prompt.setText(store.draft)
        val restored = restoredPending()
        if (restored != null) {
            val threadId = restored.threadId
            if (!threadId.isNullOrBlank() && store.activeThreadId() != threadId &&
                store.threads().any { it.id == threadId }
            ) {
                store.switchThread(threadId)
            }
        }
        pending = restored
        draftAttachments = store.draftAttachments()
        answer = store.answer()
        reference = store.reference
        renderedAnswerKey = null
        renderedLinksKey = null
        renderedCard = null
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        renderedOutboxKey = null
        renderedAttachmentsKey = null
        render()
        if (restored?.resume == true) {
            runRequest(restored)
        } else if (restored?.autoRetry == true && restored.canRetry && visible) {
            val delay = (restored.nextAttemptAt - System.currentTimeMillis()).coerceAtLeast(0L)
            scheduleAutoRetry(restored, if (delay == 0L) 2_000L else delay)
        }
    }

    private fun startBackgroundMonitorIfWaiting() {
        val activeUrl = server?.url.orEmpty()
        if (activeUrl.isEmpty() || saving) return
        val request = store.outbox().firstOrNull {
            it.resume && it.id != null && !it.expiresNow() && it.serverUrl == activeUrl
        } ?: return
        ReplyMonitorService.start(this, activeUrl, request.key, request.prompt)
    }

    override fun onPause() {
        super.onPause()
        // Starting from onPause keeps the foreground-service start allowed on
        // Android 12+ while the activity is still considered foreground.
        startBackgroundMonitorIfWaiting()
    }

    override fun onStop() {
        flushDraft()
        visible = false
        animationRunning = false
        main.removeCallbacks(animate)
        main.removeCallbacks(stagePoll)
        main.removeCallbacks(playbackProgress)
        cancelAutoRetry()
        unregisterConnectivity()
        cancelCalls()
        if (!audio.active) playWhenReady = false
        super.onStop()
    }

    override fun onSaveInstanceState(state: Bundle) {
        super.onSaveInstanceState(state)
        flushDraft()
        settingsDialog?.findViewById<EditText>(R.id.url)?.let {
            state.putString(CONNECTION_URL, it.text.toString())
        }
        pendingCameraFile?.let { state.putString(CAMERA_FILE, it.absolutePath) }
    }

    override fun onDestroy() {
        main.removeCallbacks(clearUndoTimeout)
        main.removeCallbacks(animate)
        main.removeCallbacks(stagePoll)
        main.removeCallbacks(playbackProgress)
        undoDeleteRunnable?.let { main.removeCallbacks(it) }
        cancelAutoRetry()
        unregisterConnectivity()
        settingsCall?.cancel()
        capabilitiesCall?.cancel()
        cancelCall?.cancel()
        settingsDialog?.dismiss()
        localDataDialog?.dismiss()
        cancelInAppDictation(keepPrompt = true)
        cancelMediaCalls()
        if (!isChangingConfigurations) {
            pendingCameraFile?.delete()
            pendingCameraFile = null
            audio.setCallbacks({}, {})
            audio.release()
            audioModel.audio = null
        } else {
            audio.setCallbacks({}, {})
        }
        workers.shutdown()
        super.onDestroy()
    }

    private fun offerUndo(previous: String) {
        undoSnapshot = previous
        main.removeCallbacks(clearUndoTimeout)
        main.postDelayed(clearUndoTimeout, UNDO_TIMEOUT_MS)
        render()
    }

    private fun clearUndo() {
        if (undoSnapshot == null) return
        undoSnapshot = null
        main.removeCallbacks(clearUndoTimeout)
    }

    private fun clearPrompt() {
        val current = prompt.text.toString()
        if (current.isEmpty()) return
        internalEdit = true
        prompt.setText("")
        internalEdit = false
        offerUndo(current)
    }

    private fun restoreUndo() {
        val snapshot = undoSnapshot ?: return
        clearUndo()
        internalEdit = true
        prompt.setText(snapshot)
        prompt.setSelection(prompt.length())
        internalEdit = false
        render()
    }

    private fun dictatePrompt() {
        if (inAppListening) {
            cancelInAppDictation(keepPrompt = false)
            return
        }
        if (canUseInAppDictation()) startInAppDictation() else startExternalDictation()
    }

    private fun startInAppDictation() {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            microphonePermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        val recognizer = try {
            SpeechRecognizer.createSpeechRecognizer(this)
        } catch (_: Exception) {
            startExternalDictation()
            return
        }
        speechRecognizer = recognizer
        inAppListening = true
        dictationBase = prompt.text.toString()
        setProgress(getString(R.string.dictation_listening))
        render()
        recognizer.setRecognitionListener(object : RecognitionListener {
            override fun onReadyForSpeech(params: Bundle?) = Unit
            override fun onBeginningOfSpeech() = Unit
            override fun onRmsChanged(rmsdB: Float) = Unit
            override fun onBufferReceived(buffer: ByteArray?) = Unit
            override fun onEndOfSpeech() = Unit
            override fun onEvent(eventType: Int, params: Bundle?) = Unit

            override fun onPartialResults(partialResults: Bundle?) {
                if (!inAppListening) return
                val partial = partialResults
                    ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                    ?.firstOrNull()?.trim().orEmpty()
                if (partial.isEmpty()) return
                val separator = if (dictationBase.lastOrNull()?.isWhitespace() == false) " " else ""
                val next = (dictationBase + separator + partial).take(maxPromptChars)
                internalEdit = true
                prompt.setText(next)
                prompt.setSelection(prompt.length())
                internalEdit = false
                render()
            }

            override fun onResults(results: Bundle?) {
                if (!inAppListening) return
                val words = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                    ?.firstOrNull()?.trim().orEmpty()
                val base = dictationBase
                finishInAppDictation()
                if (words.isNotEmpty()) applyDictationResult(base, words)
            }

            override fun onError(error: Int) {
                if (!inAppListening) return
                finishInAppDictation()
                restoreDictationBase()
                when (error) {
                    SpeechRecognizer.ERROR_NO_MATCH, SpeechRecognizer.ERROR_SPEECH_TIMEOUT ->
                        setError(getString(R.string.dictation_no_match), null)
                    SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> {
                        setError(getString(R.string.dictation_permission), null)
                        startExternalDictation(permissionFallback = true)
                    }
                    else -> {
                        setProgress(getString(R.string.dictation_unavailable_fallback))
                        startExternalDictation()
                    }
                }
            }
        })
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_PROMPT, getString(R.string.prompt_hint))
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
            putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag())
        }
        try {
            recognizer.startListening(intent)
        } catch (_: Exception) {
            finishInAppDictation()
            startExternalDictation()
        }
    }

    private fun finishInAppDictation() {
        inAppListening = false
        speechRecognizer?.let { recognizer ->
            runCatching { recognizer.cancel() }
            runCatching { recognizer.destroy() }
        }
        speechRecognizer = null
        if (::dictate.isInitialized) render()
    }

    private fun cancelInAppDictation(keepPrompt: Boolean) {
        if (!inAppListening && speechRecognizer == null) return
        val base = dictationBase
        finishInAppDictation()
        if (!keepPrompt) {
            dictationBase = base
            restoreDictationBase()
        }
    }

    private fun restoreDictationBase() {
        if (dictationBase == prompt.text.toString()) return
        internalEdit = true
        prompt.setText(dictationBase.take(maxPromptChars))
        prompt.setSelection(prompt.length())
        internalEdit = false
        render()
    }

    private fun startExternalDictation(permissionFallback: Boolean = false) {
        @Suppress("DEPRECATION")
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_PROMPT, getString(R.string.prompt_hint))
        }
        try {
            externalDictationLauncher.launch(intent)
        } catch (_: ActivityNotFoundException) {
            setError(getString(if (permissionFallback) R.string.dictation_permission else R.string.dictation_no_app), null)
        } catch (_: SecurityException) {
            setError(getString(R.string.dictation_permission), null)
        }
    }

    private fun handleExternalDictationResult(resultCode: Int, data: Intent?) {
        if (resultCode == RESULT_CANCELED) return
        if (resultCode != RESULT_OK) {
            setError(getString(R.string.dictation_failed), null)
            return
        }
        val words = data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()?.trim()
        if (words.isNullOrEmpty()) return
        applyDictationResult(prompt.text.toString(), words)
    }

    internal fun applyDictationResult(base: String, words: String) {
        val before = prompt.text.toString()
        if (base != before) {
            internalEdit = true
            prompt.setText(base.take(maxPromptChars))
            prompt.setSelection(prompt.length())
            internalEdit = false
        }
        val separator = if (prompt.text.lastOrNull()?.isWhitespace() == false) " " else ""
        internalEdit = true
        prompt.append(separator + words)
        prompt.setSelection(prompt.length())
        internalEdit = false
        if (prompt.text.toString() != before) offerUndo(before)
    }

    private fun performExport(uri: Uri) {
        val saved = runCatching {
            contentResolver.openOutputStream(uri, "w")?.use { output ->
                output.write(store.exportData().toString(2).toByteArray(Charsets.UTF_8))
            } ?: error("no stream")
        }.isSuccess
        if (saved) Toast.makeText(this, R.string.export_done, Toast.LENGTH_SHORT).show()
        else setError(getString(R.string.export_failed), null)
    }

    private fun performImport(uri: Uri) {
        val imported = runCatching {
            val encoded = contentResolver.openInputStream(uri)?.bufferedReader(Charsets.UTF_8)?.use { reader ->
                val builder = StringBuilder()
                val buffer = CharArray(4096)
                var total = 0
                while (true) {
                    val count = reader.read(buffer)
                    if (count < 0) break
                    total += count
                    if (total > MAX_BACKUP_CHARS) error("backup too large")
                    builder.append(buffer, 0, count)
                }
                builder.toString()
            } ?: error("no stream")
            store.importData(encoded)
        }.getOrDefault(false)
        if (imported) {
            val previousAppearance = resources.configuration.uiMode and android.content.res.Configuration.UI_MODE_NIGHT_MASK
            reloadAfterLocalDataChange()
            setStatus(getString(R.string.import_done))
            val nextNight = if (store.appearance == AppearanceMode.DARK) {
                android.content.res.Configuration.UI_MODE_NIGHT_YES
            } else if (store.appearance == AppearanceMode.LIGHT) {
                android.content.res.Configuration.UI_MODE_NIGHT_NO
            } else {
                previousAppearance
            }
            if (nextNight != previousAppearance && store.appearance != AppearanceMode.SYSTEM) recreate()
        } else {
            setError(getString(R.string.import_failed), null)
        }
    }

    @Suppress("DEPRECATION", "OVERRIDE_DEPRECATION")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        // Compatibility for the legacy request codes still exercised by older callers/tests.
        when (requestCode) {
            DICTATE_PROMPT -> handleExternalDictationResult(resultCode, data)
            REQUEST_EXPORT_DATA -> if (resultCode == RESULT_OK) data?.data?.let(::performExport)
            REQUEST_IMPORT_DATA -> if (resultCode == RESULT_OK) data?.data?.let(::performImport)
        }
    }

    internal fun handleScannedServer(normalized: String?, raw: String?) {
        val server = normalized?.let { runCatching { Server.fromInput(it).url }.getOrNull() }
            ?: QrPayload.serverFromScan(raw)?.url
        if (server == null) {
            if (!raw.isNullOrBlank()) setError(getString(R.string.qr_invalid_payload), null)
            return
        }
        val dialog = settingsDialog
        val urlField = dialog?.findViewById<EditText>(R.id.url)
        if (urlField != null) {
            urlField.setText(server)
            setStatus(getString(R.string.qr_prefilled))
        } else {
            showSettings(server)
        }
    }

    private fun sendNewPrompt() {
        val text = prompt.text.toString()
        if ((text.isNotBlank() || draftAttachments.isNotEmpty()) && text.length <= maxPromptChars) {
            cancelAutoRetry()
            val request = PendingRequest(
                text, UUID.randomUUID().toString(), System.currentTimeMillis(),
                reference = reference, serverUrl = server?.url,
                sessionId = store.memorySessionId(),
                threadId = store.activeThreadId(),
                attachments = draftAttachments.take(DorfApi.MAX_ATTACHMENTS),
            )
            submitNewPrompt(request)
        }
    }

    private fun submitNewPrompt(request: PendingRequest) {
        if (requestCall != null) return
        val connection = server
        if (connection == null) {
            showSettings()
            return
        }
        if (request.serverUrl == null) {
            val preview = listOfNotNull(request.prompt, request.reference?.question, request.reference?.answer)
            AlertDialog.Builder(this)
                .setTitle(R.string.confirm_server_title)
                .setMessage(getString(R.string.confirm_server_message, connection.url, preview.joinToString("\n\n")))
                .setPositiveButton(R.string.retry) { _, _ ->
                    if (visible && connection == server) submitNewPrompt(request.copy(serverUrl = connection.url))
                }
                .setNegativeButton(android.R.string.cancel, null).show()
            return
        }
        clearUndo()
        flushDraft()
        audioCall?.cancel()
        audioCall = null
        audio.stop()
        getSystemService(InputMethodManager::class.java).hideSoftInputFromWindow(prompt.windowToken, 0)
        playWhenReady = !muted
        runNewRequest(request)
    }

    private fun runNewRequest(request: PendingRequest) {
        val connection = server ?: return
        if (requestCall != null || !request.retryable || request.serverUrl != connection.url) return
        cancelAutoRetry()
        setProgress(getString(R.string.sending))
        val call = ApiCall()
        requestCall = call
        saving = true
        writesInFlight++
        render()
        writer.execute {
            val saved = runCatching { store.enqueuePending(request) }.getOrDefault(false)
            main.post {
                writesInFlight--
                if (visible && requestCall === call) {
                    requestCall = null
                    saving = false
                    if (saved) {
                        val current = store.pending()
                        pending = current
                        if (current?.key == request.key && current.resume) {
                            startNetwork(connection, current)
                        } else {
                            setStatus(getString(R.string.outbox_queued_count, store.outboxCount()))
                            render()
                        }
                    } else {
                        showRequestSaveFailure(request)
                    }
                }
            }
        }
    }

    private fun submitFromScreen(request: PendingRequest, replace: Boolean = false) {
        if (requestCall != null) return
        val connection = server
        if (connection == null) {
            showSettings()
            return
        }
        if (request.serverUrl == null) {
            val preview = listOfNotNull(request.prompt, request.reference?.question, request.reference?.answer)
            AlertDialog.Builder(this)
                .setTitle(R.string.confirm_server_title)
                .setMessage(getString(R.string.confirm_server_message, connection.url, preview.joinToString("\n\n")))
                .setPositiveButton(R.string.retry) { _, _ ->
                    if (visible && connection == server) submitFromScreen(request.copy(serverUrl = connection.url))
                }
                .setNegativeButton(android.R.string.cancel, null).show()
            return
        }
        clearUndo()
        flushDraft()
        audioCall?.cancel()
        audioCall = null
        audio.stop()
        getSystemService(InputMethodManager::class.java).hideSoftInputFromWindow(prompt.windowToken, 0)
        playWhenReady = !muted
        runRequest(request, replace)
    }

    private var saving = false

    // A single writer outlives configuration changes. Network work may only
    // start after the corresponding prompt or acknowledgement is durable.
    private fun persist(write: () -> Boolean, complete: (Boolean) -> Unit) {
        val call = ApiCall()
        requestCall = call
        saving = true
        writesInFlight++
        render()
        writer.execute {
            val saved = runCatching(write).getOrDefault(false)
            main.post {
                writesInFlight--
                if (visible && requestCall === call) {
                    requestCall = null
                    saving = false
                    complete(saved)
                }
            }
        }
    }

    private fun runRequest(request: PendingRequest, replace: Boolean = false) {
        val connection = server ?: return
        if (requestCall != null || !request.retryable || request.serverUrl != connection.url) return
        cancelAutoRetry()
        setProgress(getString(if (request.id == null) R.string.sending else R.string.waiting))
        persist({ store.savePending(request, replace) }) { saved ->
            if (saved) {
                val current = store.pending()
                if (current?.key == request.key && current.resume) startNetwork(connection, current)
                else showRequestSaveFailure(request)
            } else {
                showRequestSaveFailure(request)
            }
        }
    }

    private fun showRequestSaveFailure(request: PendingRequest) {
        val current = restoredPending()
        pending = if (current?.key == request.key) current.copy(resume = false) else current
        playWhenReady = false
        setError(getString(R.string.request_save_failed), null)
        render()
    }

    private fun ensureNotificationPermission() {
        if (Build.VERSION.SDK_INT < 33 || askedNotificationPermission) return
        if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        askedNotificationPermission = true
        notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    private fun syncDraftAttachments(request: PendingRequest) {
        if (draftAttachments.isEmpty()) return
        val uploaded = request.attachments.associateBy { it.localId }
        val next = draftAttachments.map { draft -> uploaded[draft.localId] ?: draft }
        if (next != draftAttachments) {
            draftAttachments = next
            store.saveDraftAttachments(draftAttachments)
            renderedAttachmentsKey = null
        }
    }

    private fun uploadAttachmentsThenStart(connection: Server, request: PendingRequest) {
        if (requestCall != null) return
        val call = ApiCall()
        requestCall = call
        pending = request
        setProgress(getString(R.string.uploading_attachment))
        render()
        runIo(call, {
            val api = DorfApi(connection)
            var working = request
            val now = System.currentTimeMillis()
            for (index in working.attachments.indices) {
                val attachment = working.attachments[index]
                val expired = attachment.expiresAt?.let { it * 1000L <= now + 30_000L } == true
                if (attachment.remoteId != null && !expired) continue
                val path = attachment.path ?: throw ApiFailure(
                    "The attached image is missing on this phone.", false, category = FailureCategory.CLIENT,
                )
                val file = File(path)
                if (!file.isFile) throw ApiFailure(
                    "The attached image is missing on this phone.", false, category = FailureCategory.CLIENT,
                )
                val uploaded = api.uploadAttachment(call, file, attachment.mime, attachment.fileName)
                val updatedAttachment = attachment.copy(
                    remoteId = uploaded.attachmentId,
                    mediaId = uploaded.mediaId,
                    remoteUrl = uploaded.url,
                    mime = uploaded.mime,
                    bytes = uploaded.bytes,
                    width = uploaded.width.takeIf { it > 0 } ?: attachment.width,
                    height = uploaded.height.takeIf { it > 0 } ?: attachment.height,
                    expiresAt = uploaded.expiresAt,
                )
                working = working.copy(
                    attachments = working.attachments.toMutableList().apply { set(index, updatedAttachment) }
                )
                if (!store.savePending(working, replace = false)) {
                    throw ApiFailure("Couldn't save the uploaded attachment.", false, category = FailureCategory.CLIENT)
                }
            }
            working
        }) { result ->
            if (requestCall !== call) return@runIo
            requestCall = null
            result.fold(
                onSuccess = { updated ->
                    pending = updated
                    syncDraftAttachments(updated)
                    startNetwork(connection, updated)
                },
                onFailure = { error ->
                    val latest = store.pendingByKey(request.key) ?: request
                    pending = latest
                    syncDraftAttachments(latest)
                    failRequest(latest, error)
                },
            )
        }
    }

    private fun startNetwork(connection: Server, request: PendingRequest) {
        if (request.id == null && request.uploadsPending()) {
            uploadAttachmentsThenStart(connection, request)
            return
        }
        pending = request
        if (request.id != null) ensureNotificationPermission()
        val call = ApiCall()
        requestCall = call
        stageAttempt = 0
        stageDelayMs = 2_000L
        lastRequestState = null
        setProgress(getString(if (request.id == null) R.string.sending else R.string.waiting))
        render()
        if (request.id != null) scheduleStagePoll(stageDelayMs)
        runIo(call, { DorfApi(connection).advanceRequest(call, request) }) { result ->
            if (requestCall !== call) return@runIo
            requestCall = null
            cancelStage()
            result.fold(
                onSuccess = { progress ->
                    when (progress) {
                        is RequestProgress.Acknowledged -> runRequest(progress.request)
                        is RequestProgress.Completed -> {
                            val reply = progress.answer.copy(
                                prompt = request.prompt,
                                savedAt = System.currentTimeMillis(),
                                threadId = request.threadId?.takeUnless { it == "main" },
                                promptAttachmentCount = request.attachments.size,
                            )
                            flushDraft()
                            persist({ store.saveAnswer(reply, request) }) { saved ->
                                receiveAnswer(reply, saved)
                            }
                        }
                    }
                },
                onFailure = { failRequest(request, it) },
            )
        }
    }

    private fun pauseWaiting() {
        if (saving) return
        val request = pending ?: return
        val call = requestCall ?: return
        val paused = request.copy(resume = false, autoRetry = false)
        cancelAutoRetry()
        call.cancel()
        cancelStage()
        playWhenReady = false
        persist({ store.savePending(paused, replace = false) }) { saved ->
            if (!saved) {
                setStatus(getString(R.string.pause_failed))
                pending = restoredPending()
                render()
            } else {
                pending = paused
                setStatus(getString(R.string.waiting_paused))
                render()
            }
        }
    }

    private fun failRequest(request: PendingRequest, error: Throwable) {
        playWhenReady = false
        val failure = error as? ApiFailure
        val retryable = failure == null || failure.retryable || (request.id != null && failure.needsAccess)
        val autoRetryCapable = failure != null && failure.retryable && failure.category in setOf(
            FailureCategory.NETWORK, FailureCategory.DNS, FailureCategory.TIMEOUT,
            FailureCategory.RATE_LIMITED, FailureCategory.QUEUE_FULL,
            FailureCategory.WORKER_OFFLINE, FailureCategory.SERVER,
        ) && request.retryAttempt < MAX_AUTO_RETRIES
        val attempt = if (autoRetryCapable) request.retryAttempt + 1 else request.retryAttempt
        val baseDelay = minOf(2_000L shl minOf((attempt - 1).coerceAtLeast(0), 4), 30_000L)
        val retryAfter = (failure?.retryAfterSeconds ?: 0) * 1_000L
        val delay = minOf(maxOf(baseDelay, retryAfter), 30_000L)
        val failed = request.copy(
            resume = false, retryable = retryable,
            autoRetry = autoRetryCapable,
            retryAttempt = attempt,
            nextAttemptAt = if (autoRetryCapable) System.currentTimeMillis() + delay else 0L,
        )
        persist({ store.savePending(failed, replace = false) }) { saved ->
            pending = if (saved) failed else restoredPending()
            val message = if (saved) errorText(error) else getString(R.string.request_status_save_failed)
            setError(message, error)
            render()
            if (saved && failed.autoRetry && failed.canRetry) {
                scheduleAutoRetry(failed, delay)
            }
        }
    }

    private fun receiveAnswer(reply: Answer, saved: Boolean) {
        cancelAutoRetry()
        audioCall?.cancel()
        audioCall = null
        audio.stop()
        answer?.takeIf { it.id != reply.id }?.let { wav(it).delete() }
        answer = reply
        pending = restoredPending()
        draftAttachments = store.draftAttachments()
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        if (saved) setStatus("") else setError(getString(R.string.reply_save_failed), null)
        if (saved && pending == null && !draftDirty && reply.prompt == prompt.text.toString()) {
            reference = store.reference
            if (store.draft.isEmpty()) {
                prompt.text.clear()
                main.removeCallbacks(writeDraft)
                draftDirty = false
            }
        }
        flushDraft()
        refreshHistoryDialogs()
        render()
        if (playWhenReady && !muted && pending == null) playReply(reply)
        val next = pending
        if (saved && next != null && requestCall == null && visible) {
            if (next.resume) {
                runRequest(next)
            } else if (next.autoRetry && next.canRetry) {
                scheduleAutoRetry(next, (next.nextAttemptAt - System.currentTimeMillis()).coerceAtLeast(0L))
            }
        }
    }

    private fun refreshHistoryDialogs() {
        (fragmentManager.findFragmentByTag(ReplyHistoryDialog.LIST) as? ReplyHistoryDialog)
            ?.updateRows(store.recentReplies())
    }

    private fun playReply(reply: Answer) {
        audio.setTitle(reply.prompt?.takeIf { it.isNotBlank() } ?: getString(R.string.reply))
        if (wav(reply).isFile) {
            playWhenReady = false
            audio.play(wav(reply))
        } else {
            downloadSpeech(reply)
        }
    }

    internal fun replaySavedReply(reply: Answer) {
        if (answer?.id != reply.id) {
            answer = reply
            renderedAnswerKey = null
            renderedLinksKey = null
            render()
        }
        playReply(reply)
    }

    private fun handlePlayPause() {
        if (audio.active) {
            audio.toggle()
            return
        }
        val reply = answer ?: return
        playReply(reply)
    }

    private fun cyclePlaybackSpeed() {
        val speeds = listOf(1.0f, 1.25f, 1.5f, 2.0f)
        val next = speeds.firstOrNull { it > audio.speed + 0.01f } ?: speeds.first()
        audio.setSpeed(next)
        render()
    }

    private fun formatClipTime(millis: Int): String {
        val totalSeconds = (millis.coerceAtLeast(0) / 1000)
        return String.format(Locale.US, "%d:%02d", totalSeconds / 60, totalSeconds % 60)
    }

    private fun formatSpeed(speed: Float): String = when {
        kotlin.math.abs(speed - 1.0f) < 0.01f -> "1.0"
        kotlin.math.abs(speed - 1.25f) < 0.01f -> "1.25"
        kotlin.math.abs(speed - 1.5f) < 0.01f -> "1.5"
        kotlin.math.abs(speed - 2.0f) < 0.01f -> "2.0"
        else -> String.format(Locale.US, "%.2g", speed)
    }

    private fun updatePlaybackControls() {
        if (!::playbackControls.isInitialized) return
        val reply = answer
        playbackControls.visibility = if (reply == null) View.GONE else View.VISIBLE
        playPause.isEnabled = reply != null
        playPause.setText(
            when {
                audio.active && audio.isPaused -> R.string.playback_resume
                audio.active -> R.string.playback_pause
                else -> R.string.playback_play
            }
        )
        playPause.contentDescription = getString(
            when {
                audio.active && audio.isPaused -> R.string.playback_resume
                audio.active -> R.string.playback_pause
                else -> R.string.playback_play
            }
        )
        val speedLabel = formatSpeed(audio.speed)
        speedButton.text = getString(R.string.playback_speed_short_format, speedLabel)
        speedButton.contentDescription = getString(R.string.playback_speed, speedLabel)
        val duration = audio.durationMs
        if (!seeking) {
            seekBar.max = duration.coerceAtLeast(1)
            seekBar.progress = audio.positionMs.coerceIn(0, seekBar.max)
        }
        playbackTime.text = if (reply != null) {
            getString(
                R.string.playback_time,
                formatClipTime(if (!seeking) audio.positionMs else seekBar.progress),
                formatClipTime(duration),
            )
        } else {
            ""
        }
        main.removeCallbacks(playbackProgress)
        if (audio.active && visible) main.postDelayed(playbackProgress, 250)
    }

    private fun downloadSpeech(reply: Answer) {
        val connection = server ?: return
        if (audioCall != null || answer?.id != reply.id) return
        val call = ApiCall()
        audioCall = call
        playWhenReady = true
        render()
        val staging = runCatching { File.createTempFile("speech-", ".tmp", cacheDir) }.getOrNull()
        if (staging == null) {
            audioCall = null
            setError(getString(R.string.audio_cache_failed), null)
            render()
            return
        }
        runIo(
            call, { DorfApi(connection).fetchSpeech(call, reply.id, staging, reply.speechOnDemand) },
            discard = { staging.delete() },
        ) { result ->
            audioCall = null
            val ready = result.getOrNull() == true && staging.renameTo(wav(reply))
            staging.delete()
            val autoplay = playWhenReady
            playWhenReady = false
            if (ready && autoplay) audio.play(wav(reply))
            if (!ready && autoplay && requestCall == null) {
                val reason = result.exceptionOrNull() as? ApiFailure
                setError(reason?.message ?: getString(R.string.audio_unavailable), reason)
            }
            render()
        }
    }

    private fun stopSpeech() {
        audioCall?.cancel()
        audioCall = null
        playWhenReady = false
        audio.stop()
    }

    private fun setReference(value: ReplyReference?) {
        val bounded = value?.let {
            ReplyReference(
                it.question.take(capabilities.maxFollowupQuestionChars),
                it.answer.take(capabilities.maxFollowupAnswerChars),
            )
        }
        reference = bounded
        store.reference = bounded
        render()
    }

    internal fun followUp(reply: Answer, row: ResultRow? = null) {
        setReference(reply.reference(row))
        prompt.requestFocus()
        findViewById<android.widget.ScrollView>(R.id.screen).smoothScrollTo(0, 0)
        getSystemService(InputMethodManager::class.java).showSoftInput(prompt, InputMethodManager.SHOW_IMPLICIT)
    }

    internal fun isPinned(question: String?) =
        question != null && PinCatalog.canonical(question) in pins

    internal fun togglePin(question: String) {
        val id = PinCatalog.canonical(question)
        if (id.isBlank()) return
        fun save(values: List<String>) {
            store.savePins(values)
            refreshPins()
            render()
        }
        when {
            id in pins -> save(pins - id)
            pins.size < 3 -> save(pins + id)
            else -> AlertDialog.Builder(this).setTitle(R.string.replace_pin)
                .setItems(pins.map(::pinLabel).toTypedArray()) { _, index ->
                    save(pins.toMutableList().apply { set(index, id) })
                }.setNegativeButton(android.R.string.cancel, null).show()
        }
    }

    private fun pinLabel(id: String): String {
        val canonical = PinCatalog.canonical(id)
        if (canonical == PinCatalog.SERVICE_HEALTH || canonical == PinCatalog.GPU_LOAD) {
            return PinCatalog.displayLabel(this, canonical)
        }
        return capabilities.checks.firstOrNull { it.id == canonical }?.label ?: canonical
    }

    private fun pinPrompt(id: String): String {
        val canonical = PinCatalog.canonical(id)
        return when (canonical) {
            PinCatalog.SERVICE_HEALTH -> "Service health"
            PinCatalog.GPU_LOAD -> "GPU load"
            else -> capabilities.checks.firstOrNull { it.id == canonical }?.label ?: canonical
        }
    }

    private fun fillPromptFromPin(id: String) {
        val text = pinPrompt(id)
        prompt.setText(text)
        prompt.setSelection(prompt.length())
        render()
    }

    private fun showManagePins() {
        if (pins.isEmpty()) return
        val labels = pins.map { getString(R.string.unpin_pin_description, pinLabel(it)) }
        AlertDialog.Builder(this)
            .setTitle(R.string.pinned_questions_title)
            .setMessage(R.string.manage_pins_hint)
            .setItems(labels.toTypedArray()) { _, which ->
                pins.getOrNull(which)?.let(::togglePin)
            }
            .setPositiveButton(R.string.close, null)
            .show()
    }

    private fun refreshPins() {
        pins = store.pinnedIds()
        val strip = findViewById<LinearLayout>(R.id.pins)
        strip.removeAllViews()
        val density = resources.displayMetrics.density
        for (id in pins) {
            val label = pinLabel(id)
            val wrap = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = android.view.Gravity.CENTER_VERTICAL
            }
            val button = Button(this, null, 0, R.style.PinnedQuestion).apply {
                text = label
                maxWidth = (200 * density).toInt()
                maxLines = 2
                ellipsize = android.text.TextUtils.TruncateAt.END
                contentDescription = label
                setOnClickListener { fillPromptFromPin(id) }
                setOnLongClickListener {
                    togglePin(id)
                    true
                }
            }
            val unpin = Button(this, null, 0, R.style.Action).apply {
                text = getString(R.string.unpin_symbol)
                contentDescription = getString(R.string.unpin_pin_description, label)
                minWidth = (48 * density).toInt()
                minHeight = (48 * density).toInt()
                setOnClickListener { togglePin(id) }
            }
            wrap.addView(button)
            wrap.addView(unpin)
            strip.addView(wrap)
        }
        managePinsButton.visibility = if (pins.isEmpty()) View.GONE else View.VISIBLE
        updateDynamicShortcuts()
    }

    private fun updateDynamicShortcuts() {
        runCatching {
            val manager = getSystemService(ShortcutManager::class.java) ?: return
            val limit = (manager.maxShortcutCountPerActivity - 2).coerceAtLeast(0)
            val shortcuts = pins.take(limit).map { id ->
                val label = pinLabel(id)
                ShortcutInfo.Builder(this, "pin-" + Integer.toHexString(id.hashCode()))
                    .setShortLabel(label.take(25))
                    .setLongLabel(label)
                    .setIcon(Icon.createWithResource(this, R.drawable.ic_stat_dorf))
                    .setIntent(
                        Intent(this, MainActivity::class.java).apply {
                            action = ACTION_PIN
                            putExtra(EXTRA_PIN_ID, id)
                        }
                    )
                    .build()
            }
            manager.setDynamicShortcuts(shortcuts)
        }
    }

    private fun renderCard(reply: Answer?) {
        val card = reply?.card
        if (card === renderedCard) return
        renderedCard = card
        val panel = findViewById<LinearLayout>(R.id.result_card)
        panel.removeAllViews()
        panel.visibility = if (card == null) View.GONE else View.VISIBLE
        if (card == null) return
        val checked = card.checkedTime()
        panel.addView(TextView(this, null, 0, R.style.Detail).apply { text = getString(R.string.measured_at, checked) })
        for (reading in card.rows) {
            val row = layoutInflater.inflate(R.layout.result_row, panel, false)
            row.findViewById<TextView>(R.id.result_label).text = reading.label
            row.findViewById<TextView>(R.id.result_detail).text = reading.detail
            val stateLabel = getString(if (reading.attention) R.string.needs_attention else R.string.reading_ok)
            row.contentDescription = getString(R.string.reading_description, reading.label, reading.detail, stateLabel)
            row.isFocusable = true
            row.findViewById<View>(R.id.indicator).apply {
                setBackgroundColor(getColor(if (reading.attention) R.color.gold else R.color.sage))
                contentDescription = stateLabel
            }
            row.setOnClickListener { followUp(reply, reading) }
            panel.addView(row)
        }
    }

    internal fun copyReply(text: String) {
        getSystemService(ClipboardManager::class.java)
            .setPrimaryClip(ClipData.newPlainText(getString(R.string.reply), text))
        if (Build.VERSION.SDK_INT < 33) Toast.makeText(this, R.string.reply_copied, Toast.LENGTH_SHORT).show()
    }

    internal fun recentReplies(): List<Answer> = store.recentReplies()

    internal fun deleteReply(id: String): Boolean {
        val before = store.recentReplies()
        val index = before.indexOfFirst { it.id == id }
        val removed = if (index >= 0) before[index] else null
        if (!store.deleteReply(id)) return false
        if (removed != null) {
            lastDeletedReply = removed
            lastDeletedIndex = index
            undoDeleteRunnable?.let { main.removeCallbacks(it) }
            val hide = Runnable {
                lastDeletedReply = null
                undoDeleteRunnable = null
                if (::undoDelete.isInitialized) render()
            }
            undoDeleteRunnable = hide
            main.postDelayed(hide, UNDO_TIMEOUT_MS)
        }
        if (answer?.id == id) {
            answer = store.answer()
            if (answer == null) stopSpeech()
            if (reference != null && reference == answer?.reference()) reference = store.reference
            renderedAnswerKey = null
            renderedLinksKey = null
            renderedCard = null
            renderedAnswerMediaKey = null
        }
        renderedTimelineKey = null
        refreshHistoryDialogs()
        render()
        return true
    }

    private fun undoDeleteReply() {
        val reply = lastDeletedReply ?: return
        val index = lastDeletedIndex
        clearUndoDelete()
        if (store.restoreReply(reply, index)) {
            if (answer == null || answer?.id == reply.id) answer = store.answer()
            refreshHistoryDialogs()
        }
        render()
    }

    private fun clearUndoDelete() {
        lastDeletedReply = null
        undoDeleteRunnable?.let { main.removeCallbacks(it) }
        undoDeleteRunnable = null
    }

    internal fun clearReplyHistory(): Boolean {
        if (!store.clearHistory()) {
            Toast.makeText(this, R.string.clear_history_failed, Toast.LENGTH_SHORT).show()
            return false
        }
        clearUndoDelete()
        if (requestCall == null) stopSpeech()
        answer?.let { wav(it).delete() }
        answer = null
        reference = null
        renderedAnswerKey = null
        renderedLinksKey = null
        renderedCard = null
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        refreshHistoryDialogs()
        render()
        return true
    }

    internal fun shareReply(text: String) {
        val send = Intent(Intent.ACTION_SEND).apply {
            type = "text/plain"
            putExtra(Intent.EXTRA_TEXT, text)
        }
        try {
            startActivity(Intent.createChooser(send, getString(R.string.share_reply_chooser)))
        } catch (_: ActivityNotFoundException) {
            copyReply(text)
        }
    }

    private fun wav(reply: Answer) = File(
        cacheDir, "dorf-${UUID.nameUUIDFromBytes(store.serverUrl.toByteArray())}-${reply.id}.wav"
    )

    private fun renderAnswer(reply: Answer?) {
        val key = reply?.let { "${it.id}:${it.text.hashCode()}" }
        if (key == renderedAnswerKey && answerView.text.isNotEmpty()) return
        renderedAnswerKey = key
        if (reply == null) {
            answerView.text = ""
            return
        }
        answerView.text = answerDisplayText(reply.text)
        copyCodeButton.visibility = if (extractCodeForCopy(reply.text).isNotEmpty()) View.VISIBLE else View.GONE
    }

    private fun appendInlineStyled(out: SpannableStringBuilder, line: String) {
        var i = 0
        while (i < line.length) {
            when {
                line.startsWith("**", i) -> {
                    val close = line.indexOf("**", i + 2)
                    if (close > i + 2) {
                        val start = out.length
                        out.append(line, i + 2, close)
                        out.setSpan(StyleSpan(Typeface.BOLD), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                        i = close + 2
                    } else {
                        out.append(line[i]); i++
                    }
                }
                line[i] == '`' -> {
                    val close = line.indexOf('`', i + 1)
                    if (close > i + 1) {
                        val start = out.length
                        out.append(line, i + 1, close)
                        out.setSpan(TypefaceSpan("monospace"), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                        i = close + 1
                    } else {
                        out.append(line[i]); i++
                    }
                }
                line[i] == '[' -> {
                    val closeLabel = line.indexOf("](", i + 1)
                    val closeUrl = if (closeLabel > 0) line.indexOf(')', closeLabel + 2) else -1
                    if (closeLabel > 0 && closeUrl > closeLabel + 2) {
                        val label = line.substring(i + 1, closeLabel)
                        val url = line.substring(closeLabel + 2, closeUrl).trim('<', '>')
                        if (url.startsWith("http://", ignoreCase = true) ||
                            url.startsWith("https://", ignoreCase = true)
                        ) {
                            val start = out.length
                            out.append(label.ifEmpty { url })
                            out.setSpan(clickableSpan(url), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                            i = closeUrl + 1
                        } else {
                            out.append(line[i]); i++
                        }
                    } else {
                        out.append(line[i]); i++
                    }
                }
                (line.startsWith("http://", i, ignoreCase = true) ||
                    line.startsWith("https://", i, ignoreCase = true)) -> {
                    var end = i
                    while (end < line.length && !line[end].isWhitespace() && line[end] !in "<>\"'") end++
                    while (end > i && line[end - 1] in ".,;:!?)]") end--
                    val url = line.substring(i, end)
                    val start = out.length
                    out.append(url)
                    out.setSpan(clickableSpan(url), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                    i = end
                }
                else -> {
                    out.append(line[i]); i++
                }
            }
        }
    }

    private fun answerDisplayText(text: String): CharSequence {
        val out = SpannableStringBuilder()
        val lines = text.split("\n")
        var inCodeBlock = false
        for ((index, line) in lines.withIndex()) {
            if (line.trimStart().startsWith("```")) {
                inCodeBlock = !inCodeBlock
                if (index < lines.lastIndex) out.append("\n")
                continue
            }
            if (inCodeBlock) {
                val start = out.length
                out.append(line)
                out.setSpan(TypefaceSpan("monospace"), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            } else {
                appendInlineStyled(out, line)
            }
            if (index < lines.lastIndex) out.append("\n")
        }
        return out
    }

    private fun clickableSpan(url: String): ClickableSpan = object : ClickableSpan() {
        override fun onClick(widget: View) = openLink(url)
        override fun updateDrawState(ds: android.text.TextPaint) {
            ds.color = getColor(R.color.sage)
            ds.isUnderlineText = true
        }
    }

    private fun extractCodeForCopy(text: String): String {
        val blocks = mutableListOf<String>()
        val fenced = Regex("```[^\\n]*\\n([\\s\\S]*?)```").findAll(text).map { it.groupValues[1].trimEnd() }
        blocks.addAll(fenced.filter { it.isNotBlank() })
        if (blocks.isEmpty()) {
            Regex("`([^`\\n]+)`").findAll(text).forEach { blocks.add(it.groupValues[1]) }
        }
        return blocks.joinToString("\n\n")
    }

    private fun extractTextLinks(text: String): List<String> {
        val links = mutableListOf<String>()
        Regex("\\[[^\\]]*\\]\\(\\s*<?(https?://[^)\\s>]+)>?\\s*\\)").findAll(text).forEach {
            links.add(it.groupValues[1])
        }
        Regex("https?://[^\\s<>\"']+").findAll(text).forEach { match ->
            var url = match.value
            while (url.isNotEmpty() && url.last() in ".,;:!?)]") url = url.dropLast(1)
            links.add(url)
        }
        return links
    }

    private fun renderLinks(reply: Answer?) {
        val links = buildList {
            if (reply != null) {
                addAll(reply.links)
                addAll(extractTextLinks(reply.text))
            }
        }.filter {
            it.startsWith("http://", ignoreCase = true) || it.startsWith("https://", ignoreCase = true)
        }.distinctBy { it.lowercase() }.take(5)
        val key = links.joinToString("\n")
        if (key == renderedLinksKey) return
        renderedLinksKey = key
        answerLinks.removeAllViews()
        answerLinks.visibility = if (links.isEmpty()) View.GONE else View.VISIBLE
        for (url in links) {
            val button = Button(this, null, 0, R.style.Action).apply {
                text = url
                maxLines = 1
                ellipsize = android.text.TextUtils.TruncateAt.MIDDLE
                contentDescription = getString(R.string.open_link, url)
                setOnClickListener { openLink(url) }
                setOnLongClickListener {
                    copyReply(url)
                    true
                }
            }
            answerLinks.addView(button)
        }
    }

    private fun openLink(url: String) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
        } catch (_: ActivityNotFoundException) {
            copyReply(url)
            setError(getString(R.string.link_open_failed), null)
        }
    }

    private fun copyCode() {
        val code = answer?.let { extractCodeForCopy(it.text) }.orEmpty()
        if (code.isEmpty()) return
        getSystemService(ClipboardManager::class.java)
            .setPrimaryClip(ClipData.newPlainText(getString(R.string.copy_code), code))
        if (Build.VERSION.SDK_INT < 33) Toast.makeText(this, R.string.code_copied, Toast.LENGTH_SHORT).show()
    }

    private fun copyDiagnostics() {
        val details = lastFailureDetails.ifBlank { status.text.toString() }
        if (details.isBlank()) return
        getSystemService(ClipboardManager::class.java)
            .setPrimaryClip(ClipData.newPlainText(getString(R.string.copy_details), details))
        if (Build.VERSION.SDK_INT < 33) Toast.makeText(this, R.string.details_copied, Toast.LENGTH_SHORT).show()
    }

    private fun toggleExpanded(view: TextView) {
        val collapsedLines = if (view.id == R.id.reference_label) 2 else 3
        if (view.maxLines > collapsedLines) {
            view.maxLines = collapsedLines
            view.ellipsize = android.text.TextUtils.TruncateAt.END
        } else {
            view.maxLines = Int.MAX_VALUE
            view.ellipsize = null
        }
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun decodeThumbnail(file: File, sampleSize: Int = 2): Bitmap? = runCatching {
        if (!file.isFile) return@runCatching null
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.absolutePath, bounds)
        var sample = 1
        while (sample < sampleSize && bounds.outWidth / (sample * 2) > 0 && bounds.outHeight / (sample * 2) > 0) sample *= 2
        BitmapFactory.decodeFile(file.absolutePath, BitmapFactory.Options().apply { inSampleSize = sample })
    }.getOrNull()

    private fun renderAttachments() {
        val key = draftAttachments.joinToString("|") { "${it.localId}:${it.remoteId}" }
        if (key == renderedAttachmentsKey) return
        renderedAttachmentsKey = key
        attachmentsStrip.visibility = if (draftAttachments.isEmpty()) View.GONE else View.VISIBLE
        attachmentsRow.removeAllViews()
        for (item in draftAttachments) {
            val chip = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(4), dp(4), dp(4), dp(4))
            }
            val thumb = ImageView(this).apply {
                layoutParams = LinearLayout.LayoutParams(dp(56), dp(56))
                scaleType = ImageView.ScaleType.CENTER_CROP
                contentDescription = getString(R.string.attachment_preview_description, item.fileName)
                item.path?.let { path -> decodeThumbnail(File(path))?.let(::setImageBitmap) }
                setOnClickListener { showAttachmentPreview(item) }
            }
            val label = TextView(this, null, 0, R.style.Detail).apply {
                text = getString(
                    R.string.attachment_chip, item.fileName,
                    Formatter.formatShortFileSize(this@MainActivity, item.bytes),
                )
                maxLines = 2
                ellipsize = android.text.TextUtils.TruncateAt.END
                setPadding(dp(6), 0, dp(4), 0)
            }
            val remove = Button(this, null, 0, R.style.Action).apply {
                text = getString(R.string.unpin_symbol)
                contentDescription = getString(R.string.remove_attachment, item.fileName)
                minWidth = dp(48)
                minHeight = dp(48)
                setOnClickListener { removeDraftAttachment(item.localId) }
            }
            chip.addView(thumb)
            chip.addView(label)
            chip.addView(remove)
            attachmentsRow.addView(chip)
        }
        val canAdd = draftAttachments.size < DorfApi.MAX_ATTACHMENTS
        if (::attachmentsRow.isInitialized) {
            val attach = findViewById<Button?>(R.id.attach_image)
            val camera = findViewById<Button?>(R.id.camera_image)
            attach?.isEnabled = canAdd
            camera?.isEnabled = canAdd
        }
    }

    private fun showAttachmentPreview(item: PendingAttachment) {
        val image = ImageView(this).apply {
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_CENTER
            item.path?.let { decodeThumbnail(File(it), 1) }?.let(::setImageBitmap)
            contentDescription = getString(R.string.attachment_preview_description, item.fileName)
        }
        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(8), dp(16), dp(8))
            addView(image, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(280)))
        }
        AlertDialog.Builder(this)
            .setTitle(item.fileName)
            .setView(wrap)
            .setPositiveButton(R.string.close, null)
            .show()
    }

    private fun attachImageFromPicker() {
        if (server == null) {
            showSettings()
            return
        }
        if (draftAttachments.size >= DorfApi.MAX_ATTACHMENTS) {
            setError(getString(R.string.attachment_limit, DorfApi.MAX_ATTACHMENTS), null)
            return
        }
        try {
            pickImageLauncher.launch(arrayOf("image/*"))
        } catch (_: ActivityNotFoundException) {
            setError(getString(R.string.attachment_picker_unavailable), null)
        }
    }

    private fun requestCameraCapture() {
        if (server == null) {
            showSettings()
            return
        }
        if (draftAttachments.size >= DorfApi.MAX_ATTACHMENTS) {
            setError(getString(R.string.attachment_limit, DorfApi.MAX_ATTACHMENTS), null)
            return
        }
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            launchCameraCapture()
        } else {
            cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }
    }

    private fun launchCameraCapture() {
        if (draftAttachments.size >= DorfApi.MAX_ATTACHMENTS) {
            setError(getString(R.string.attachment_limit, DorfApi.MAX_ATTACHMENTS), null)
            return
        }
        val file = File(cacheDir, "capture-${UUID.randomUUID()}.jpg")
        pendingCameraFile = file
        try {
            val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", file)
            takePictureLauncher.launch(uri)
        } catch (_: Exception) {
            pendingCameraFile?.delete()
            pendingCameraFile = null
            setError(getString(R.string.camera_unavailable), null)
        }
    }

    private fun handleCameraCaptureResult(saved: Boolean) {
        val file = pendingCameraFile
        pendingCameraFile = null
        if (file == null) return
        if (!saved || !file.isFile || file.length() <= 0L) {
            file.delete()
            return
        }
        processAttachmentUri(Uri.fromFile(file), deleteSource = true)
    }

    private fun processAttachmentUri(uri: Uri, deleteSource: Boolean = false) {
        val targetServer = server?.url
        if (targetServer == null) {
            if (deleteSource) runCatching { contentResolver.delete(uri, null, null) }
            showSettings()
            return
        }
        if (draftAttachments.size >= DorfApi.MAX_ATTACHMENTS) {
            setError(getString(R.string.attachment_limit, DorfApi.MAX_ATTACHMENTS), null)
            return
        }
        setProgress(getString(R.string.attachment_processing))
        val appContext = applicationContext
        workers.execute {
            val result = runCatching { AttachmentProcessor.process(appContext, uri, targetServer) }
            if (deleteSource) runCatching { uri.path?.let { File(it).delete() } }
            main.post {
                if (server?.url != targetServer) {
                    result.getOrNull()?.path?.let { File(it).delete() }
                    return@post
                }
                result.fold(
                    onSuccess = { processed ->
                        if (draftAttachments.size >= DorfApi.MAX_ATTACHMENTS) {
                            processed.path?.let { File(it).delete() }
                            setError(getString(R.string.attachment_limit, DorfApi.MAX_ATTACHMENTS), null)
                        } else {
                            draftAttachments = draftAttachments + processed
                            store.saveDraftAttachments(draftAttachments)
                            renderedAttachmentsKey = null
                            setProgress("")
                            render()
                        }
                    },
                    onFailure = { error ->
                        setError(error.message ?: getString(R.string.attachment_failed), null)
                        render()
                    },
                )
            }
        }
    }

    private fun removeDraftAttachment(localId: String) {
        val removed = draftAttachments.firstOrNull { it.localId == localId }
        draftAttachments = draftAttachments.filter { it.localId != localId }
        store.saveDraftAttachments(draftAttachments)
        removed?.path?.let { path ->
            val inUse = store.outbox().any { request -> request.attachments.any { it.path == path } }
            if (!inUse) File(path).delete()
        }
        renderedAttachmentsKey = null
        render()
    }

    private fun renderAnswerMedia(reply: Answer?) {
        val media = reply?.media.orEmpty()
        val key = media.joinToString("|") { "${it.id}:${it.mime}" }
        if (key == renderedAnswerMediaKey) return
        renderedAnswerMediaKey = key
        answerMedia.removeAllViews()
        answerMedia.visibility = if (media.isEmpty()) View.GONE else View.VISIBLE
        for (item in media) {
            val image = ImageView(this).apply {
                layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(220))
                scaleType = ImageView.ScaleType.CENTER_INSIDE
                adjustViewBounds = true
                contentDescription = getString(R.string.media_image_description, item.id)
                setOnClickListener { showMediaPreview(item) }
            }
            answerMedia.addView(image)
            loadMediaImage(image, item)
        }
    }

    private fun mediaKey(media: MediaRef): String? {
        val url = server?.url ?: return null
        return "$url:${media.id}"
    }

    private fun loadMediaImage(view: ImageView, media: MediaRef, force: Boolean = false) {
        val connection = server ?: return
        val key = "${connection.url}:${media.id}"
        val cached = MediaCache.fileFor(this, connection.url, media)
        if (!force && MediaCache.isFresh(cached)) {
            mediaFiles[key] = cached
            decodeThumbnail(cached)?.let(view::setImageBitmap)
            return
        }
        loadMediaFile(media, force) { file ->
            if (server?.url != connection.url) return@loadMediaFile
            if (file != null) {
                decodeThumbnail(file)?.let(view::setImageBitmap)
            } else {
                view.setImageResource(android.R.drawable.ic_menu_close_clear_cancel)
                view.contentDescription = getString(R.string.media_unavailable)
            }
        }
    }

    private fun loadMediaFile(media: MediaRef, force: Boolean, complete: (File?) -> Unit) {
        val connection = server ?: run { complete(null); return }
        val key = "${connection.url}:${media.id}"
        val cached = MediaCache.fileFor(this, connection.url, media)
        if (!force && MediaCache.isFresh(cached)) {
            mediaFiles[key] = cached
            complete(cached)
            return
        }
        if (!force && mediaMissing.contains(key)) {
            complete(null)
            return
        }
        if (mediaLoading.contains(key)) {
            mediaWaiters.getOrPut(key) { mutableListOf() }.add(complete)
            return
        }
        mediaLoading.add(key)
        mediaWaiters[key] = mutableListOf(complete)
        val call = ApiCall()
        mediaCalls[key] = call
        val appContext = applicationContext
        workers.execute {
            val result = runCatching {
                val api = DorfApi(connection)
                if (force && cached.exists()) cached.delete()
                MediaCache.ensure(appContext, connection.url, api, call, media)
            }
            main.post {
                mediaLoading.remove(key)
                if (mediaCalls[key] === call) mediaCalls.remove(key)
                val waiters = mediaWaiters.remove(key).orEmpty()
                if (call.cancelled || server?.url != connection.url) return@post
                result.fold(
                    onSuccess = { file ->
                        mediaFiles[key] = file
                        mediaMissing.remove(key)
                        for (waiter in waiters) waiter(file)
                    },
                    onFailure = { error ->
                        val failure = error as? ApiFailure
                        if (failure?.status == 404) {
                            mediaMissing.add(key)
                            mediaFiles.remove(key)
                            for (waiter in waiters) waiter(null)
                        } else {
                            if (force) setError(errorText(error), error)
                            for (waiter in waiters) waiter(null)
                        }
                    },
                )
            }
        }
    }

    private fun showMediaPreview(media: MediaRef) {
        val image = ImageView(this).apply {
            layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(300))
            scaleType = ImageView.ScaleType.FIT_CENTER
            contentDescription = getString(R.string.media_image_description, media.id)
        }
        val message = TextView(this, null, 0, R.style.Detail).apply {
            text = getString(R.string.media_loading)
        }
        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(8), dp(16), dp(8))
            addView(image)
            addView(message)
        }
        fun refresh(force: Boolean) {
            val key = mediaKey(media)
            val ready = key?.let { mediaFiles[it] }?.takeIf { it.isFile }
            if (ready != null && !force) {
                decodeThumbnail(ready, 1)?.let(image::setImageBitmap)
                message.text = ""
            } else {
                message.text = getString(R.string.media_loading)
                loadMediaFile(media, force) { file ->
                    if (file != null) {
                        decodeThumbnail(file, 1)?.let(image::setImageBitmap)
                        message.text = ""
                    } else {
                        message.text = getString(R.string.media_unavailable)
                    }
                }
            }
        }
        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.media_preview_title)
            .setView(wrap)
            .setPositiveButton(R.string.media_share, null)
            .setNeutralButton(R.string.media_download, null)
            .setNegativeButton(R.string.close, null)
            .create()
        dialog.show()
        applyDialogSizing(dialog)
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val key = mediaKey(media)
            val file = key?.let { mediaFiles[it] }?.takeIf { it.isFile }
                ?: MediaCache.fileFor(this, server?.url.orEmpty(), media).takeIf { MediaCache.isFresh(it) }
            if (file != null) shareMediaFile(file, media) else setError(getString(R.string.media_not_ready), null)
        }
        dialog.setButton(AlertDialog.BUTTON_NEUTRAL, getString(R.string.media_save)) { _, _ ->
            val key = mediaKey(media)
            val file = key?.let { mediaFiles[it] }?.takeIf { it.isFile }
                ?: MediaCache.fileFor(this, server?.url.orEmpty(), media).takeIf { MediaCache.isFresh(it) }
            if (file != null) {
                pendingSaveMedia = file
                try {
                    saveMediaLauncher.launch("${media.id}.${MediaCache.extensionFor(media.mime)}")
                } catch (_: ActivityNotFoundException) {
                    pendingSaveMedia = null
                    setError(getString(R.string.media_save_failed), null)
                }
            } else {
                setError(getString(R.string.media_not_ready), null)
            }
        }
        dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener {
            refresh(force = true)
        }
        refresh(force = false)
    }

    private fun shareMediaFile(file: File, media: MediaRef) {
        runCatching {
            val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", file)
            val send = Intent(Intent.ACTION_SEND).apply {
                type = media.mime
                putExtra(Intent.EXTRA_STREAM, uri)
                clipData = ClipData.newUri(contentResolver, media.id, uri)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            startActivity(Intent.createChooser(send, getString(R.string.media_share_chooser)))
        }.onFailure {
            setError(getString(R.string.media_share_failed), null)
        }
    }

    private fun formatTurnTime(stamp: Long): String {
        if (stamp <= 0L) return ""
        return DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(Date(stamp))
    }

    private fun renderThreadPanel() {
        val active = store.activeThread()
        val messages = store.messagesForThread(active.id)
        val key = buildString {
            append(active.id).append('|').append(active.title).append('|').append(messages.size)
            for (reply in messages) {
                append('|').append(reply.id).append(':').append(reply.text.hashCode())
                append(':').append(reply.prompt?.hashCode()).append(':').append(reply.savedAt)
                append(':').append(reply.media.joinToString(",") { it.id })
                append(':').append(reply.promptAttachmentCount)
            }
        }
        if (key == renderedTimelineKey) return
        renderedTimelineKey = key
        threadTitle.text = active.title
        threadTitle.contentDescription = getString(R.string.thread_current_description, active.title)
        timeline.removeAllViews()
        if (messages.isEmpty()) {
            timeline.addView(TextView(this, null, 0, R.style.Detail).apply {
                text = getString(R.string.thread_empty)
                setPadding(0, dp(8), 0, dp(8))
            })
            return
        }
        for (reply in messages) {
            val turn = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(0, dp(6), 0, dp(6))
            }
            val stamp = formatTurnTime(reply.savedAt)
            val prompt = reply.prompt
            if (!prompt.isNullOrBlank()) {
                turn.addView(TextView(this, null, 0, R.style.Detail).apply {
                    text = if (stamp.isEmpty()) getString(R.string.timeline_you) else
                        getString(R.string.timeline_turn_time, getString(R.string.timeline_you), stamp)
                    setTypeface(typeface, Typeface.BOLD)
                })
                turn.addView(TextView(this).apply {
                    text = prompt
                    setTextColor(getColor(R.color.gold))
                    setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 15f)
                })
                if (reply.promptAttachmentCount > 0) {
                    turn.addView(TextView(this, null, 0, R.style.Detail).apply {
                        text = getString(R.string.timeline_attachments, reply.promptAttachmentCount)
                    })
                }
            }
            turn.addView(TextView(this, null, 0, R.style.Detail).apply {
                text = if (stamp.isEmpty()) getString(R.string.timeline_dorf) else
                    getString(R.string.timeline_turn_time, getString(R.string.timeline_dorf), stamp)
                setTypeface(typeface, Typeface.BOLD)
            })
            turn.addView(TextView(this).apply {
                text = reply.text
                setTextColor(getColor(R.color.ink))
                setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 15f)
            })
            for (item in reply.media) {
                val image = ImageView(this).apply {
                    layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(140))
                    scaleType = ImageView.ScaleType.CENTER_INSIDE
                    adjustViewBounds = true
                    contentDescription = getString(R.string.media_image_description, item.id)
                    setOnClickListener { showMediaPreview(item) }
                }
                turn.addView(image)
                loadMediaImage(image, item)
            }
            val follow = Button(this, null, 0, R.style.Action).apply {
                text = getString(R.string.follow_up)
                contentDescription = getString(R.string.follow_up_turn_description, reply.prompt ?: reply.text.take(40))
                setOnClickListener { followUpFromTurn(reply) }
            }
            turn.addView(follow)
            timeline.addView(turn)
        }
    }

    private fun showThreadsDialog() {
        val threads = store.threads()
        val activeId = store.activeThreadId()
        val labels = threads.map { thread ->
            val count = store.messagesForThread(thread.id).size
            val title = if (thread.id == activeId) getString(R.string.thread_current_item, thread.title) else thread.title
            getString(R.string.thread_list_item, title, count)
        }.toTypedArray()
        var dialog: AlertDialog? = null
        dialog = AlertDialog.Builder(this)
            .setTitle(R.string.threads_title)
            .setItems(labels) { _, which ->
                threads.getOrNull(which)?.let { thread ->
                    dialog?.dismiss()
                    switchToThread(thread.id)
                }
            }
            .setNeutralButton(R.string.thread_new) { _, _ -> createNewThread() }
            .setPositiveButton(R.string.thread_rename) { _, _ -> showRenameThreadDialog() }
            .setNegativeButton(R.string.thread_delete) { _, _ -> confirmDeleteThread() }
            .create()
        dialog.show()
        applyDialogSizing(dialog)
    }

    private fun showThreadMenu() {
        AlertDialog.Builder(this)
            .setTitle(R.string.thread_menu)
            .setItems(arrayOf(getString(R.string.thread_rename), getString(R.string.thread_delete))) { _, which ->
                when (which) {
                    0 -> showRenameThreadDialog()
                    1 -> confirmDeleteThread()
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun showRenameThreadDialog() {
        val thread = store.activeThread()
        val input = EditText(this).apply {
            hint = getString(R.string.thread_title_hint)
            contentDescription = getString(R.string.thread_title_hint)
            setText(thread.title)
            setSelection(thread.title.length)
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.thread_rename)
            .setView(input)
            .setPositiveButton(R.string.save) { _, _ ->
                if (store.renameThread(thread.id, input.text.toString())) {
                    renderedTimelineKey = null
                    render()
                } else {
                    setError(getString(R.string.thread_rename_failed), null)
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun confirmDeleteThread() {
        val thread = store.activeThread()
        AlertDialog.Builder(this)
            .setTitle(R.string.thread_delete_title)
            .setMessage(getString(R.string.thread_delete_message, thread.title))
            .setPositiveButton(R.string.thread_delete) { _, _ ->
                if (store.deleteThread(thread.id)) {
                    mediaFiles.clear()
                    mediaMissing.clear()
                    answer = store.messagesForThread().lastOrNull()
                    renderedAnswerKey = null
                    renderedLinksKey = null
                    renderedCard = null
                    renderedAnswerMediaKey = null
                    renderedTimelineKey = null
                    refreshHistoryDialogs()
                    render()
                } else {
                    setError(getString(R.string.thread_delete_failed), null)
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun createNewThread() {
        store.createThread()
        answer = store.messagesForThread().lastOrNull()
        renderedAnswerKey = null
        renderedLinksKey = null
        renderedCard = null
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        render()
    }

    private fun switchToThreadSilently(id: String) {
        store.switchThread(id)
    }

    private fun switchToThread(id: String) {
        if (!store.switchThread(id)) return
        answer = store.messagesForThread(id).lastOrNull()
        renderedAnswerKey = null
        renderedLinksKey = null
        renderedCard = null
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        render()
    }

    private fun followUpFromTurn(reply: Answer) {
        val target = reply.threadId ?: "main"
        if (store.activeThreadId() != target && store.threads().any { it.id == target }) {
            store.switchThread(target)
        }
        answer = reply
        renderedAnswerKey = null
        renderedLinksKey = null
        renderedCard = null
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        followUp(reply)
        render()
    }

    private fun outboxStatus(request: PendingRequest): String = buildString {
        val labels = buildList {
            when {
                request.id == null && request.resume -> add(getString(R.string.outbox_sending))
                request.id != null && request.resume -> add(getString(R.string.outbox_waiting_server))
                request.autoRetry -> add(getString(R.string.outbox_retry_pending, request.retryAttempt))
                request.retryable && !request.resume -> add(getString(R.string.outbox_paused))
                else -> add(getString(R.string.outbox_queued))
            }
            if (request.attachments.isNotEmpty()) add(getString(R.string.timeline_attachments, request.attachments.size))
        }
        append(labels.joinToString(" · "))
    }

    private fun renderOutbox() {
        val items = store.outbox()
        val key = items.joinToString("|") {
            "${it.key}:${it.id}:${it.resume}:${it.retryable}:${it.autoRetry}:${it.retryAttempt}:${it.attachments.size}"
        } + ":" + (requestCall != null) + ":" + (pending?.key ?: "")
        if (key == renderedOutboxKey) return
        renderedOutboxKey = key
        outboxSection.visibility = if (items.isEmpty()) View.GONE else View.VISIBLE
        outboxCount.text = getString(R.string.outbox_count, items.size)
        outboxItems.removeAllViews()
        for ((index, item) in items.withIndex()) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(0, dp(4), 0, dp(4))
            }
            row.addView(TextView(this).apply {
                text = getString(R.string.outbox_item_position, index + 1, item.prompt.take(80))
                setTextColor(getColor(R.color.ink))
                setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, 15f)
                maxLines = 2
                ellipsize = android.text.TextUtils.TruncateAt.END
            })
            row.addView(TextView(this, null, 0, R.style.Detail).apply {
                text = outboxStatus(item)
            })
            val actions = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
            val pause = Button(this, null, 0, R.style.Action).apply {
                text = getString(if (item.resume) R.string.outbox_pause else R.string.outbox_resume)
                contentDescription = getString(
                    if (item.resume) R.string.outbox_pause_description else R.string.outbox_resume_description,
                    item.prompt.take(40),
                )
                setOnClickListener { toggleOutboxItem(item) }
            }
            val retry = Button(this, null, 0, R.style.Action).apply {
                text = getString(R.string.outbox_retry)
                contentDescription = getString(R.string.outbox_retry_description, item.prompt.take(40))
                visibility = if (item.canRetry || item.autoRetry) View.VISIBLE else View.GONE
                setOnClickListener { retryOutboxItem(item) }
            }
            val cancel = Button(this, null, 0, R.style.Action).apply {
                text = getString(R.string.outbox_cancel)
                contentDescription = getString(R.string.outbox_cancel_description, item.prompt.take(40))
                visibility = if (item.id != null && capabilities.requestCancel) View.VISIBLE else View.GONE
                setOnClickListener { cancelOutboxItem(item) }
            }
            val remove = Button(this, null, 0, R.style.Action).apply {
                text = getString(R.string.outbox_remove)
                contentDescription = getString(R.string.outbox_remove_description, item.prompt.take(40))
                setOnClickListener { removeOutboxItem(item) }
            }
            actions.addView(pause)
            actions.addView(retry)
            actions.addView(cancel)
            actions.addView(remove)
            row.addView(actions)
            outboxItems.addView(row)
        }
    }

    private fun toggleOutboxItem(item: PendingRequest) {
        val latest = store.pendingByKey(item.key) ?: item
        if (latest.resume) {
            if (latest.serverUrl != server?.url && latest.serverUrl != null) return
            val paused = latest.copy(resume = false, autoRetry = false, nextAttemptAt = 0L)
            if (pending?.key == latest.key && requestCall != null) {
                cancelAutoRetry()
                requestCall?.cancel()
                requestCall = null
                saving = false
                cancelStage()
                playWhenReady = false
            }
            store.savePending(paused, replace = false)
            pending = restoredPending()
            setStatus(getString(R.string.waiting_paused))
            render()
        } else {
            val resumed = latest.copy(resume = true, autoRetry = false, nextAttemptAt = 0L)
            store.savePending(resumed, replace = false)
            pending = restoredPending()
            if (store.pending()?.key == resumed.key && requestCall == null && visible) {
                runRequest(resumed, replace = false)
            } else {
                render()
            }
        }
    }

    private fun retryOutboxItem(item: PendingRequest) {
        val latest = store.pendingByKey(item.key) ?: item
        val retried = latest.copy(
            resume = true, retryable = true, autoRetry = false, retryAttempt = 0,
            nextAttemptAt = 0L,
        )
        store.savePending(retried, replace = false)
        pending = restoredPending()
        if (store.pending()?.key == retried.key && requestCall == null && visible) {
            runRequest(retried, replace = false)
        } else {
            setStatus(getString(R.string.outbox_queued_count, store.outboxCount()))
            render()
        }
    }

    private fun removeOutboxItem(item: PendingRequest) {
        val latest = store.pendingByKey(item.key) ?: item
        if (pending?.key == latest.key && requestCall != null) {
            cancelAutoRetry()
            requestCall?.cancel()
            requestCall = null
            saving = false
            cancelStage()
            playWhenReady = false
        }
        if (store.clearPending(latest)) {
            pending = restoredPending()
            setStatus(getString(R.string.outbox_removed))
            render()
            val next = pending
            if (next?.resume == true && requestCall == null && visible) runRequest(next)
        } else {
            setError(getString(R.string.outbox_update_failed), null)
            render()
        }
    }

    private fun cancelOutboxItem(item: PendingRequest) {
        val connection = server ?: return
        val request = store.pendingByKey(item.key) ?: item
        val id = request.id
        if (!capabilities.requestCancel || id == null || request.serverUrl != connection.url) {
            removeOutboxItem(request)
            return
        }
        val call = ApiCall()
        cancelCall = call
        setProgress(getString(R.string.cancelling_request))
        render()
        runIo(call, { DorfApi(connection).cancelRequest(call, id) }) { result ->
            if (cancelCall === call) cancelCall = null
            result.fold(
                onSuccess = { outcome ->
                    when (outcome) {
                        is CancelOutcome.Cancelled, is CancelOutcome.Unknown -> {
                            if (pending?.key == request.key && requestCall != null) {
                                requestCall?.cancel()
                                requestCall = null
                                saving = false
                                cancelStage()
                            }
                            store.clearPending(request)
                            pending = restoredPending()
                            setStatus(
                                getString(
                                    if (outcome is CancelOutcome.Cancelled) R.string.cancel_request_done
                                    else R.string.cancel_request_expired
                                )
                            )
                            render()
                        }
                        is CancelOutcome.AlreadyFinished -> {
                            val finished = request.copy(
                                resume = false, retryable = true, autoRetry = false,
                                retryAttempt = 0, nextAttemptAt = 0L,
                            )
                            store.savePending(finished, replace = false)
                            pending = restoredPending()
                            setStatus(getString(R.string.cancel_request_finished))
                            render()
                        }
                    }
                },
                onFailure = { error ->
                    setError(errorText(error), error)
                    render()
                },
            )
        }
    }

    private fun cancelMediaCalls() {
        for (call in mediaCalls.values) call.cancel()
        mediaCalls.clear()
        mediaLoading.clear()
        mediaWaiters.clear()
    }

    private fun resetPerServerUiState() {
        cancelMediaCalls()
        mediaFiles.clear()
        mediaMissing.clear()
        renderedAttachmentsKey = null
        renderedAnswerMediaKey = null
        renderedTimelineKey = null
        renderedOutboxKey = null
        renderedAnswerKey = null
        renderedLinksKey = null
        renderedCard = null
        draftAttachments = store.draftAttachments()
    }

    private fun render() {
        val context = reference
        findViewById<View>(R.id.reference_panel).visibility = if (context == null) View.GONE else View.VISIBLE
        findViewById<TextView>(R.id.reference_label).text = context?.let { getString(R.string.reference_label, it.question) }
        val showPins = pins.isNotEmpty()
        findViewById<View>(R.id.pin_strip).visibility = if (showPins) View.VISIBLE else View.GONE
        managePinsButton.visibility = if (showPins) View.VISIBLE else View.GONE
        val pin = findViewById<Button>(R.id.pin_question)
        pin.visibility = if (answer?.prompt.isNullOrBlank()) View.GONE else View.VISIBLE
        pin.setText(if (isPinned(answer?.prompt)) R.string.unpin_question else R.string.pin_question)
        renderCard(answer)
        renderAnswer(answer)
        renderLinks(answer)
        renderAnswerMedia(answer)
        renderAttachments()
        renderThreadPanel()
        renderOutbox()
        promptCounter.text = getString(R.string.prompt_counter, prompt.length(), maxPromptChars)
        val undo = undoSnapshot
        promptAction.setText(if (undo != null) R.string.undo_prompt else R.string.clear_prompt)
        promptAction.contentDescription = getString(
            if (undo != null) R.string.undo_prompt_description else R.string.clear_prompt_description
        )
        promptAction.isEnabled = undo != null || prompt.text.isNotBlank()
        val request = pending
        val samePrompt = request != null && request.prompt == prompt.text.toString() && request.reference == reference
        val action = when {
            !samePrompt || requestCall != null -> R.string.send
            request?.canRetry == true && request.id != null -> R.string.check_reply
            request?.canRetry == true -> R.string.retry
            else -> R.string.ask_again
        }
        send.setText(action)
        send.isEnabled = requestCall == null &&
            (prompt.text.isNotBlank() || draftAttachments.isNotEmpty()) &&
            prompt.length() <= maxPromptChars &&
            (request?.canRetry != true || draftAttachments.isEmpty() || request.attachments.isNotEmpty())
        retry.setText(when {
            samePrompt -> R.string.ask_again
            request?.id != null -> R.string.check_reply
            else -> R.string.retry_previous
        })
        stopWaiting.visibility = if (!saving && requestCall != null && request?.id != null) View.VISIBLE else View.GONE
        retry.visibility = if (requestCall == null && request?.canRetry == true) View.VISIBLE else View.GONE
        val accepted = request != null && request.id != null && request.serverUrl == server?.url
        val canCancel = capabilities.requestCancel && !saving && accepted && cancelCall == null &&
            (requestCall != null || request?.canRetry == true || request?.resume == false)
        cancelRequestButton.visibility = if (canCancel) View.VISIBLE else View.GONE
        cancelRequestButton.isEnabled = cancelCall == null
        cancelRequestButton.setText(if (cancelCall != null) R.string.cancelling_request else R.string.cancel_request)
        answerPanel.visibility = if (answer == null) View.GONE else View.VISIBLE
        answeredPrompt.text = answer?.prompt
        answeredPrompt.visibility = if (answer?.prompt == null) View.GONE else View.VISIBLE
        replay.isEnabled = answer != null && requestCall == null && audioCall == null &&
            (server != null || answer?.let { wav(it).isFile } == true)
        val canStop = audio.active || playWhenReady && (audioCall != null || requestCall != null)
        stop.visibility = if (canStop) View.VISIBLE else View.GONE
        copyStatus.visibility = if (statusIsError && status.text.isNotBlank()) View.VISIBLE else View.GONE
        dictate.setText(if (inAppListening) R.string.stop_dictating else R.string.dictate)
        dictate.contentDescription = getString(if (inAppListening) R.string.stop_dictating else R.string.dictate)
        if (::undoDelete.isInitialized) {
            undoDelete.visibility = if (lastDeletedReply != null) View.VISIBLE else View.GONE
        }
        updateAnimation()
        updatePlaybackControls()
    }

    private fun showSettings(draftUrl: String? = null) {
        if (settingsDialog != null || requestCall != null) {
            if (requestCall != null) setError(getString(R.string.wait_before_connection_change), null)
            return
        }
        val builder = AlertDialog.Builder(this)
        val fields = LayoutInflater.from(builder.context).inflate(R.layout.connection_fields, null)
        val url = fields.findViewById<EditText>(R.id.url)
        val feedback = fields.findViewById<TextView>(R.id.feedback)
        val preview = fields.findViewById<TextView>(R.id.url_preview)
        val paste = fields.findViewById<Button>(R.id.paste_url)
        val savedList = fields.findViewById<Button>(R.id.saved_servers)
        url.setText(draftUrl ?: store.serverUrl)
        val dialog = builder.setTitle(R.string.connection).setView(fields)
            .setNegativeButton(android.R.string.cancel, null)
            .setNeutralButton(R.string.test_connection, null)
            .setPositiveButton(R.string.save, null).create()
        settingsDialog = dialog
        dialog.setOnDismissListener {
            settingsCall?.cancel()
            settingsCall = null
            settingsDialog = null
        }
        dialog.show()
        applyDialogSizing(dialog)
        val test = dialog.getButton(AlertDialog.BUTTON_NEUTRAL)
        fun report(message: String) {
            feedback.text = message
            feedback.visibility = if (message.isEmpty()) View.GONE else View.VISIBLE
        }
        fun updatePreview() {
            val raw = url.text.toString().trim()
            if (raw.isEmpty()) {
                preview.text = ""
                return
            }
            val server = runCatching { Server.fromInput(raw) }.getOrNull()
            preview.text = if (server != null) {
                getString(R.string.url_preview, server.url)
            } else {
                getString(R.string.url_preview_invalid)
            }
        }
        fun formChanged() {
            settingsCall?.cancel()
            settingsCall = null
            test.isEnabled = true
            report("")
            updatePreview()
        }
        val watcher = object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) = formChanged()
        }
        url.addTextChangedListener(watcher)
        updatePreview()
        url.requestFocus()

        fun proposed(): Server? = try {
            Server.fromInput(url.text.toString())
        } catch (error: IllegalArgumentException) {
            report(error.message.orEmpty())
            null
        }

        fun applyConnection(connection: Server, reportError: (String) -> Unit): Boolean {
            flushDraft()
            val changedServer = store.serverUrl != connection.url
            if (runCatching { store.saveServer(connection) }.getOrNull() != true) {
                reportError(getString(R.string.save_failed))
                return false
            }
            if (changedServer) {
                cancelAutoRetry()
                cancelCalls()
                stopSpeech()
                server = connection
                resetPerServerUiState()
                answer = store.answer()
                reference = store.reference
                pending = restoredPending()
                pending?.threadId?.takeIf { tid -> store.threads().any { it.id == tid } }?.let(::switchToThreadSilently)
                prompt.setText(store.draft)
                refreshPins()
                restoreFailed = false
                val cached = store.capabilities(connection.url)
                applyCapabilities(cached ?: ServerCapabilities.FALLBACK)
            }
            server = connection
            restoreFailed = false
            setStatus(getString(R.string.saved))
            render()
            loadCapabilities(connection, force = true)
            val request = pending
            if (visible && request?.resume == true) runRequest(request)
            return true
        }

        paste.setOnClickListener {
            val clip = getSystemService(ClipboardManager::class.java)?.primaryClip
            val text = clip?.takeIf { it.itemCount > 0 }?.getItemAt(0)?.coerceToText(this)?.toString()?.trim()
            if (text.isNullOrEmpty()) report(getString(R.string.clipboard_empty)) else url.setText(text)
        }
        savedList.setOnClickListener {
            showSavedServersDialog { picked ->
                val connection = runCatching { Server.fromInput(picked) }.getOrNull() ?: return@showSavedServersDialog
                if (applyConnection(connection) { report(it) }) dialog.dismiss()
            }
        }
        fields.findViewById<Button>(R.id.scan_qr).setOnClickListener {
            try {
                qrScanLauncher.launch(Intent(this, QrScannerActivity::class.java))
            } catch (_: ActivityNotFoundException) {
                report(getString(R.string.qr_camera_unavailable))
            }
        }

        test.setOnClickListener {
            val connection = proposed() ?: return@setOnClickListener
            val call = ApiCall()
            settingsCall = call
            test.isEnabled = false
            report(getString(R.string.testing))
            runIo(call, {
                val api = DorfApi(connection)
                api.checkConnection(call)
                val caps = api.capabilities(call)
                store.saveCapabilities(connection.url, caps)
                caps
            }, requireVisible = false) { result ->
                settingsCall = null
                test.isEnabled = true
                result.fold(
                    onSuccess = { caps ->
                        val base = getString(R.string.test_ok)
                        val versionLabel = caps.apiVersion?.let { version ->
                            caps.gitSha?.take(7)?.let { sha ->
                                getString(R.string.server_version_sha, version, sha)
                            } ?: getString(R.string.server_version, version)
                        }
                        report(if (versionLabel == null) base else getString(R.string.server_version_extra, base, versionLabel))
                        if (server?.url == connection.url) applyCapabilities(caps)
                    },
                    onFailure = { report(errorText(it)) },
                )
            }
        }
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val connection = proposed() ?: return@setOnClickListener
            if (applyConnection(connection, ::report)) {
                dialog.dismiss()
            }
        }
    }

    private fun clearSubmittedDraft(request: PendingRequest) {
        if (prompt.text.toString() == request.prompt && reference == request.reference) {
            main.removeCallbacks(writeDraft)
            draftDirty = false
            internalEdit = true
            prompt.setText("")
            internalEdit = false
            clearUndo()
        }
    }

    private fun showSavedServersDialog(onPick: (String) -> Unit) {
        val servers = store.savedServers().filter { it.isNotBlank() }
        if (servers.isEmpty()) {
            setStatus(getString(R.string.no_saved_servers))
            return
        }
        val labels = servers.map { url ->
            getString(
                if (url == store.serverUrl) R.string.saved_server_current else R.string.saved_server_saved,
                url,
            )
        }
        var dialog: AlertDialog? = null
        dialog = AlertDialog.Builder(this)
            .setTitle(R.string.saved_servers_title)
            .setItems(labels.toTypedArray()) { _, which ->
                dialog?.dismiss()
                servers.getOrNull(which)?.let(onPick)
            }
            .setNegativeButton(R.string.close, null)
            .create()
        dialog.show()
        applyDialogSizing(dialog)
        val shown = dialog
        shown.listView.setOnItemLongClickListener { _, _, which, _ ->
            val target = servers.getOrNull(which) ?: return@setOnItemLongClickListener false
            AlertDialog.Builder(this)
                .setTitle(R.string.delete_server_title)
                .setMessage(getString(R.string.delete_server_message, target))
                .setPositiveButton(R.string.delete_server) { _, _ ->
                    if (store.removeServer(target)) {
                        stopSpeech()
                        cancelCalls()
                        server = runCatching { store.server() }.getOrNull()
                        resetPerServerUiState()
                        answer = store.answer()
                        reference = store.reference
                        pending = restoredPending()
                        prompt.setText(store.draft)
                        refreshPins()
                        if (server == null) restoreFailed = false
                        render()
                        setStatus(getString(R.string.server_removed, target))
                        shown.dismiss()
                        server?.let { loadCapabilities(it) }
                    } else {
                        setError(getString(R.string.delete_server_failed), null)
                    }
                }
                .setNegativeButton(android.R.string.cancel, null)
                .show()
            true
        }
    }

    private fun loadCapabilities(connection: Server, force: Boolean = false) {
        if (!force) {
            store.capabilities(connection.url)?.let {
                if (server?.url == connection.url) applyCapabilities(it)
                return
            }
        }
        if (capabilitiesCall != null) return
        val call = ApiCall()
        capabilitiesCall = call
        runIo(call, { DorfApi(connection).capabilities(call) }, requireVisible = false) { result ->
            if (capabilitiesCall === call) capabilitiesCall = null
            val caps = result.getOrNull() ?: ServerCapabilities.FALLBACK
            store.saveCapabilities(connection.url, caps)
            if (server?.url == connection.url) applyCapabilities(caps)
        }
    }

    internal fun applyCapabilities(caps: ServerCapabilities) {
        capabilities = caps
        val limit = caps.maxPromptChars.coerceIn(1, 20_000)
        maxPromptChars = limit
        prompt.filters = arrayOf(InputFilter.LengthFilter(limit))
        if (prompt.length() > limit) {
            internalEdit = true
            prompt.setText(prompt.text.take(limit))
            prompt.setSelection(prompt.length())
            internalEdit = false
        }
        if (::managePinsButton.isInitialized) {
            refreshPins()
            render()
        }
    }

    private fun cancelServerRequest() {
        val request = pending ?: return
        val id = request.id ?: return
        val connection = server ?: return
        if (!capabilities.requestCancel || cancelCall != null || request.serverUrl != connection.url) return
        cancelAutoRetry()
        val call = ApiCall()
        cancelCall = call
        setProgress(getString(R.string.cancelling_request))
        render()
        runIo(call, { DorfApi(connection).cancelRequest(call, id) }) { result ->
            if (cancelCall === call) cancelCall = null
            result.fold(
                onSuccess = { outcome ->
                    when (outcome) {
                        is CancelOutcome.Cancelled -> {
                            requestCall?.cancel()
                            cancelStage()
                            requestCall = null
                            saving = false
                            playWhenReady = false
                            persist({ store.clearPending(request) }) { saved ->
                                pending = restoredPending()
                                if (saved) {
                                    clearSubmittedDraft(request)
                                    setStatus(getString(R.string.cancel_request_done))
                                } else {
                                    setError(getString(R.string.cancel_request_failed), null)
                                }
                                render()
                            }
                        }
                        is CancelOutcome.AlreadyFinished -> {
                            requestCall?.cancel()
                            cancelStage()
                            requestCall = null
                            saving = false
                            playWhenReady = false
                            val finished = request.copy(
                                resume = false, retryable = true, autoRetry = false,
                                retryAttempt = 0,
                            )
                            persist({ store.savePending(finished, replace = false) }) { saved ->
                                pending = if (saved) finished else restoredPending()
                                if (saved) setStatus(getString(R.string.cancel_request_finished))
                                else setError(getString(R.string.cancel_request_failed), null)
                                render()
                            }
                        }
                        is CancelOutcome.Unknown -> {
                            requestCall?.cancel()
                            cancelStage()
                            requestCall = null
                            saving = false
                            playWhenReady = false
                            persist({ store.clearPending(request) }) { saved ->
                                pending = restoredPending()
                                if (saved) {
                                    clearSubmittedDraft(request)
                                    setStatus(getString(R.string.cancel_request_expired))
                                } else {
                                    setError(getString(R.string.cancel_request_failed), null)
                                }
                                render()
                            }
                        }
                    }
                },
                onFailure = { error ->
                    setError(errorText(error), error)
                    render()
                },
            )
        }
    }

    private fun showAbout() {
        val versionName = runCatching {
            packageManager.getPackageInfo(packageName, 0).versionName
        }.getOrNull() ?: "0.1.0"
        val build = runCatching {
            val info = packageManager.getPackageInfo(packageName, 0)
            if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else info.versionCode.toLong()
        }.getOrNull() ?: 1L
        val cachedAudio = cacheDir?.listFiles().orEmpty().filter { it.name.startsWith("dorf-") && it.name.endsWith(".wav") }
        val cachedBytes = cachedAudio.sumOf { it.length() }
        val summary = getString(
            R.string.storage_summary,
            store.recentReplies().size,
            store.pinnedIds().size,
            cachedAudio.size,
            android.text.format.Formatter.formatShortFileSize(this, cachedBytes),
        )
        val message = getString(
            R.string.help_about_message,
            getString(R.string.serve_command), versionName, build,
        ) + "\n\n" + summary
        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.help_about_title)
            .setMessage(message)
            .setNeutralButton(R.string.copy_serve_command) { _, _ ->
                getSystemService(ClipboardManager::class.java)
                    .setPrimaryClip(ClipData.newPlainText(getString(R.string.copy_serve_command), getString(R.string.serve_command)))
                Toast.makeText(this, R.string.serve_command_copied, Toast.LENGTH_SHORT).show()
            }
            .setPositiveButton(R.string.close, null)
            .create()
        dialog.show()
        applyDialogSizing(dialog)
    }

    internal fun applyDialogSizing(dialog: AlertDialog) {
        val metrics = resources.displayMetrics
        val config = resources.configuration
        val wide = config.smallestScreenWidthDp >= 600 || metrics.widthPixels > metrics.heightPixels
        if (!wide) return
        val maxWidth = resources.getDimensionPixelSize(R.dimen.dialog_max_width)
        val target = minOf(maxWidth, (metrics.widthPixels * 0.9f).toInt())
        dialog.window?.setLayout(target.coerceAtLeast(1), ViewGroup.LayoutParams.WRAP_CONTENT)
    }

    private fun applySystemNightMode(mode: AppearanceMode) {
        if (Build.VERSION.SDK_INT < 31) return
        runCatching {
            val manager = getSystemService(UiModeManager::class.java) ?: return@runCatching
            manager.setApplicationNightMode(
                when (mode) {
                    AppearanceMode.SYSTEM -> UiModeManager.MODE_NIGHT_AUTO
                    AppearanceMode.LIGHT -> UiModeManager.MODE_NIGHT_NO
                    AppearanceMode.DARK -> UiModeManager.MODE_NIGHT_YES
                }
            )
        }
    }

    private fun showLocalData() {
        if (localDataDialog != null) return
        val builder = AlertDialog.Builder(this)
        val fields = LayoutInflater.from(builder.context).inflate(R.layout.local_data_fields, null)
        val summary = fields.findViewById<TextView>(R.id.local_data_summary)
        val appearance = fields.findViewById<Button>(R.id.local_data_appearance)
        fun refreshSummary() {
            val stats = store.localDataSummary()
            summary.text = getString(
                R.string.local_data_summary,
                stats.replies,
                stats.pins,
                stats.servers,
                stats.audioFiles,
                Formatter.formatShortFileSize(this, stats.audioBytes),
                stats.orphanAudioFiles,
            )
            appearance.text = getString(
                R.string.appearance_setting,
                getString(store.appearance.labelRes),
            )
        }
        refreshSummary()
        val dialog = builder.setTitle(R.string.local_data).setView(fields)
            .setPositiveButton(R.string.close, null).create()
        localDataDialog = dialog
        dialog.setOnDismissListener { localDataDialog = null }
        fields.findViewById<Button>(R.id.local_data_appearance).setOnClickListener {
            val next = store.appearance.next()
            store.appearance = next
            applySystemNightMode(next)
            dialog.dismiss()
            recreate()
        }
        fields.findViewById<Button>(R.id.local_data_export).setOnClickListener {
            try {
                exportDataLauncher.launch("dorf-backup-${System.currentTimeMillis()}.json")
            } catch (_: ActivityNotFoundException) {
                setError(getString(R.string.export_failed), null)
            }
        }
        fields.findViewById<Button>(R.id.local_data_import).setOnClickListener {
            try {
                importDataLauncher.launch(arrayOf("application/json", "text/plain"))
            } catch (_: ActivityNotFoundException) {
                setError(getString(R.string.import_failed), null)
            }
        }
        fields.findViewById<Button>(R.id.local_data_clear_audio).setOnClickListener {
            val removed = store.clearAudioCache()
            render()
            refreshSummary()
            Toast.makeText(this, getString(R.string.local_data_audio_cleared, removed), Toast.LENGTH_SHORT).show()
        }
        fields.findViewById<Button>(R.id.local_data_prune_audio).setOnClickListener {
            val removed = store.pruneOrphanedAudio()
            refreshSummary()
            Toast.makeText(this, getString(R.string.local_data_audio_pruned, removed), Toast.LENGTH_SHORT).show()
        }
        fields.findViewById<Button>(R.id.local_data_clear_all).setOnClickListener {
            AlertDialog.Builder(this)
                .setTitle(R.string.local_data_clear_all_title)
                .setMessage(R.string.local_data_clear_all_message)
                .setPositiveButton(R.string.clear_all_data) { _, _ ->
                    if (store.clearAllLocalData()) {
                        reloadAfterLocalDataChange()
                        dialog.dismiss()
                        setStatus(getString(R.string.local_data_cleared))
                        if (store.appearance != AppearanceMode.SYSTEM) recreate()
                    } else {
                        setError(getString(R.string.local_data_clear_failed), null)
                    }
                }
                .setNegativeButton(android.R.string.cancel, null)
                .show()
        }
        dialog.show()
        applyDialogSizing(dialog)
    }

    private fun reloadAfterLocalDataChange() {
        cancelCalls()
        stopSpeech()
        clearUndoDelete()
        flushDraft()
        server = runCatching { store.server() }.getOrNull()
        restoreFailed = false
        resetPerServerUiState()
        pending = runCatching { restoredPending() }.getOrNull()
        answer = store.answer()
        reference = store.reference
        muted = store.muted
        prompt.filters = arrayOf(InputFilter.LengthFilter(maxPromptChars))
        internalEdit = true
        prompt.setText(store.draft)
        prompt.setSelection(prompt.length())
        internalEdit = false
        draftDirty = false
        refreshPins()
        applyCapabilities(server?.let { store.capabilities(it.url) } ?: ServerCapabilities.FALLBACK)
        render()
        server?.let { loadCapabilities(it) }
    }

    private fun handleIntent(intent: Intent?) {
        when (intent?.action) {
            Intent.ACTION_SEND -> {
                val shared = intent.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString()?.trim().orEmpty()
                if (shared.isNotEmpty() && requestCall == null) {
                    val before = prompt.text.toString()
                    internalEdit = true
                    prompt.setText(shared)
                    prompt.setSelection(prompt.length())
                    internalEdit = false
                    draftDirty = true
                    if (before != shared) offerUndo(before)
                    setStatus(getString(R.string.shared_text_prefilled))
                    render()
                }
            }
            Intent.ACTION_PROCESS_TEXT -> {
                val processed = intent.getCharSequenceExtra(Intent.EXTRA_PROCESS_TEXT)?.toString()?.trim().orEmpty()
                if (processed.isNotEmpty() && requestCall == null) {
                    val before = prompt.text.toString()
                    internalEdit = true
                    prompt.setText(processed)
                    prompt.setSelection(prompt.length())
                    internalEdit = false
                    draftDirty = true
                    if (before != processed) offerUndo(before)
                    render()
                }
            }
            ACTION_DICTATE -> main.post { dictatePrompt() }
            ACTION_PINS -> main.post { showManagePins() }
            ACTION_PIN -> {
                val id = intent.getStringExtra(EXTRA_PIN_ID)?.let(PinCatalog::canonical) ?: return
                pins = store.pinnedIds()
                if (id in pins) fillPromptFromPin(id)
            }
            ACTION_OPEN_REPLY -> {
                val targetServer = intent.getStringExtra(EXTRA_SERVER_URL)
                if (!targetServer.isNullOrBlank() && targetServer != store.serverUrl) {
                    val saved = runCatching { store.savedServers().contains(Server.fromInput(targetServer).url) }
                        .getOrDefault(false)
                    if (saved) {
                        cancelCalls()
                        stopSpeech()
                        runCatching { store.saveServer(Server.fromInput(targetServer)) }
                        server = runCatching { store.server() }.getOrNull()
                        resetPerServerUiState()
                        pending = restoredPending()
                        answer = store.answer()
                        reference = store.reference
                        internalEdit = true
                        prompt.setText(store.draft)
                        internalEdit = false
                        refreshPins()
                        applyCapabilities(server?.let { store.capabilities(it.url) } ?: ServerCapabilities.FALLBACK)
                    }
                }
                val replyId = intent.getStringExtra(EXTRA_REPLY_ID)
                val saved = store.recentReplies().firstOrNull { it.id == replyId } ?: store.answer()
                if (saved != null) {
                    answer = saved
                    renderedAnswerKey = null
                    renderedLinksKey = null
                    renderedCard = null
                    setStatus(getString(R.string.reply_notification_opened))
                    render()
                }
                ReplyNotifier.cancelAll(this)
            }
        }
    }

    private fun registerConnectivity() {
        if (connectivityCallback != null) return
        val manager = getSystemService(ConnectivityManager::class.java) ?: return
        online = runCatching { manager.activeNetwork != null }.getOrNull()
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                main.post {
                    online = true
                    updateOfflineBanner()
                    val retry = store.outbox().firstOrNull { it.autoRetry && it.canRetry }
                    if (retry != null) scheduleAutoRetry(retry, 0L)
                }
            }

            override fun onLost(network: Network) {
                main.post {
                    online = false
                    updateOfflineBanner()
                }
            }
        }
        connectivityCallback = callback
        runCatching { manager.registerDefaultNetworkCallback(callback) }
        updateOfflineBanner()
    }

    private fun unregisterConnectivity() {
        val callback = connectivityCallback ?: return
        connectivityCallback = null
        runCatching {
            getSystemService(ConnectivityManager::class.java)?.unregisterNetworkCallback(callback)
        }
    }

    private fun updateOfflineBanner() {
        if (!::offlineBanner.isInitialized) return
        offlineBanner.visibility = if (online == false) View.VISIBLE else View.GONE
    }

    private fun cancelAutoRetry() {
        retryRunnable?.let { main.removeCallbacks(it) }
        retryRunnable = null
    }

    private fun scheduleAutoRetry(request: PendingRequest, delayMs: Long) {
        cancelAutoRetry()
        val runnable = Runnable {
            retryRunnable = null
            if (!visible) return@Runnable
            val current = store.pendingByKey(request.key)
            if (current == null || !current.autoRetry || !current.canRetry) {
                render()
                return@Runnable
            }
            if (current.expiresNow()) {
                val expired = current.copy(autoRetry = false, nextAttemptAt = 0L)
                store.savePending(expired, replace = false)
                pending = restoredPending()
                setError(getString(R.string.request_failed), null)
                render()
                return@Runnable
            }
            if (online == false) return@Runnable
            val connection = server ?: return@Runnable
            if (current.serverUrl != connection.url) return@Runnable
            val front = store.pending()
            if (front?.key != current.key || front.id != null) {
                // Waiting behind another request: mark it ready to send when it reaches the front.
                val ready = current.copy(
                    resume = true, autoRetry = false, nextAttemptAt = 0L,
                )
                store.savePending(ready, replace = false)
                pending = restoredPending()
                render()
                return@Runnable
            }
            setProgress(getString(R.string.retrying_request))
            pending = current
            runRequest(current.copy(resume = true, autoRetry = false, nextAttemptAt = 0L), replace = false)
        }
        retryRunnable = runnable
        if (delayMs <= 0L) main.post(runnable) else main.postDelayed(runnable, delayMs)
    }

    private fun cancelCalls() {
        requestCall?.cancel()
        audioCall?.cancel()
        cancelCall?.cancel()
        capabilitiesCall?.cancel()
        cancelMediaCalls()
        cancelStage()
        requestCall = null
        audioCall = null
        cancelCall = null
        capabilitiesCall = null
        saving = false
    }

    private fun cancelStage() {
        stageCall?.cancel()
        stageCall = null
        main.removeCallbacks(stagePoll)
    }

    private fun setProgress(message: String) {
        if (!statusIsError && status.text.toString() == message) return
        statusIsError = false
        lastFailure = null
        lastFailureDetails = ""
        status.text = message
        status.visibility = if (message.isEmpty()) View.GONE else View.VISIBLE
        if (::copyStatus.isInitialized) copyStatus.visibility = View.GONE
    }

    private fun setStatus(message: String) {
        setProgress(message)
    }

    private fun setError(message: String, error: Throwable?) {
        val failure = error as? ApiFailure
        statusIsError = true
        lastFailure = failure
        lastFailureDetails = buildString {
            val category = failure?.category ?: when (error) {
                is javax.net.ssl.SSLException -> FailureCategory.TLS
                is java.net.UnknownHostException -> FailureCategory.DNS
                is java.net.SocketTimeoutException -> FailureCategory.TIMEOUT
                is ApiFailure -> error.category
                null -> FailureCategory.UNKNOWN
                else -> FailureCategory.NETWORK
            }
            appendLine("category=$category")
            failure?.code?.let { appendLine("code=$it") }
            failure?.status?.let { appendLine("http=$it") }
            failure?.retryAfterSeconds?.let { appendLine("retry_after_s=$it") }
            server?.let { appendLine("server=${it.url}") }
            appendLine("message=$message")
            failure?.details?.takeIf { it.isNotBlank() }?.let { appendLine("details=$it") }
        }
        status.text = message
        status.visibility = if (message.isEmpty()) View.GONE else View.VISIBLE
        if (::copyStatus.isInitialized) copyStatus.visibility = if (message.isEmpty()) View.GONE else View.VISIBLE
    }

    private fun errorText(error: Throwable): String = when (error) {
        is ApiFailure -> error.message.orEmpty()
        is javax.net.ssl.SSLException -> getString(R.string.error_tls)
        is java.net.UnknownHostException -> getString(R.string.error_dns)
        is java.net.SocketTimeoutException -> getString(R.string.error_timeout)
        else -> getString(R.string.error_network)
    }

    private fun <T> runIo(
        call: ApiCall,
        work: () -> T,
        discard: () -> Unit = {},
        requireVisible: Boolean = true,
        complete: (Result<T>) -> Unit,
    ) {
        workers.execute {
            val result = runCatching(work)
            main.post {
                if (!call.cancelled && (visible || !requireVisible)) complete(result) else discard()
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun applyInsets() {
        val root = findViewById<View>(R.id.screen) ?: return
        if (Build.VERSION.SDK_INT < 30) return
        val baseLeft = root.paddingLeft
        val baseTop = root.paddingTop
        val baseRight = root.paddingRight
        val baseBottom = root.paddingBottom
        window.setDecorFitsSystemWindows(false)
        window.statusBarColor = Color.TRANSPARENT
        window.navigationBarColor = Color.TRANSPARENT
        root.setOnApplyWindowInsetsListener { view, insets ->
            val safe = insets.getInsets(
                WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout() or WindowInsets.Type.ime()
            )
            view.setPadding(
                baseLeft + safe.left,
                baseTop + safe.top,
                baseRight + safe.right,
                baseBottom + safe.bottom,
            )
            insets
        }
        root.requestApplyInsets()
    }

    internal companion object {
        val writer = Executors.newSingleThreadExecutor()
        var writesInFlight = 0 // main thread only
        const val CONNECTION_URL = "connection_url"
        const val CAMERA_FILE = "camera_file"
        const val DICTATE_PROMPT = 1
        const val REQUEST_RECORD_AUDIO = 2
        const val REQUEST_NOTIFICATIONS = 3
        const val REQUEST_EXPORT_DATA = 4
        const val REQUEST_IMPORT_DATA = 5
        const val MAX_PROMPT_CHARS = 4000
        const val MAX_BACKUP_CHARS = 5 * 1024 * 1024
        const val MAX_AUTO_RETRIES = 5
        const val UNDO_TIMEOUT_MS = 6_000L
        const val ACTION_DICTATE = "com.mcgillij.dorf.action.DICTATE"
        const val ACTION_PINS = "com.mcgillij.dorf.action.PINS"
        const val ACTION_PIN = "com.mcgillij.dorf.action.PIN"
        const val ACTION_OPEN_REPLY = "com.mcgillij.dorf.action.OPEN_REPLY"
        const val EXTRA_PIN_ID = "pin_id"
        const val EXTRA_SERVER_URL = "server_url"
        const val EXTRA_REPLY_ID = "reply_id"
    }
}
