package com.mcgillij.dorf

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Typeface
import android.net.ConnectivityManager
import android.net.Network
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognizerIntent
import android.text.Editable
import android.text.InputFilter
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextWatcher
import android.text.method.LinkMovementMethod
import android.text.style.ClickableSpan
import android.text.style.StyleSpan
import android.text.style.TypefaceSpan
import android.view.LayoutInflater
import android.view.View
import android.view.WindowInsets
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import java.io.File
import java.io.InterruptedIOException
import java.util.UUID
import java.util.concurrent.Executors

class MainActivity : Activity() {
    private val main = Handler(Looper.getMainLooper())
    private val workers = Executors.newFixedThreadPool(4)
    private lateinit var store: PetStore
    private lateinit var audio: PetAudio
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
            "tts_queued", "tts_generating" -> " · " + getString(R.string.progress_tts)
            "tts_ready" -> " · " + getString(R.string.progress_tts_ready)
            else -> ""
        }
        return withElapsed + tts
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

    private fun updateAnimation() {
        if (!visible) return
        val talking = audio.active
        val thinking = requestCall != null
        val sprite = when {
            talking -> 2
            thinking -> 1
            else -> 0
        }
        pet.contentDescription = getString(
            when (sprite) {
                2 -> R.string.pet_talking
                1 -> R.string.pet_thinking
                else -> R.string.pet_idle
            }
        )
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

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        setContentView(R.layout.activity_main)
        applyInsets()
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
        audio = PetAudio(this, ::render) { setError(getString(R.string.audio_play_failed), null) }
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
        findViewById<Button>(R.id.dictate).setOnClickListener { dictatePrompt() }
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
        state?.getString(CONNECTION_URL)?.let { showSettings(it) } ?: offerLegacyDraft()
    }

    override fun onStart() {
        super.onStart()
        visible = true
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
        pending = restoredPending()
        answer = store.answer()
        reference = store.reference
        render()
        val restored = pending
        if (restored?.resume == true) {
            runRequest(restored)
        } else if (restored?.autoRetry == true && restored.canRetry && visible) {
            scheduleAutoRetry(restored, 2_000L)
        }
    }

    override fun onStop() {
        flushDraft()
        visible = false
        animationRunning = false
        main.removeCallbacks(animate)
        main.removeCallbacks(stagePoll)
        cancelAutoRetry()
        unregisterConnectivity()
        cancelCalls()
        stopSpeech()
        super.onStop()
    }

    override fun onSaveInstanceState(state: Bundle) {
        super.onSaveInstanceState(state)
        flushDraft()
        settingsDialog?.findViewById<EditText>(R.id.url)?.let {
            state.putString(CONNECTION_URL, it.text.toString())
        }
    }

    override fun onDestroy() {
        main.removeCallbacks(clearUndoTimeout)
        main.removeCallbacks(animate)
        main.removeCallbacks(stagePoll)
        cancelAutoRetry()
        unregisterConnectivity()
        settingsCall?.cancel()
        capabilitiesCall?.cancel()
        cancelCall?.cancel()
        settingsDialog?.dismiss()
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

    @Suppress("DEPRECATION")
    private fun dictatePrompt() {
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_PROMPT, getString(R.string.prompt_hint))
        }
        try {
            startActivityForResult(intent, DICTATE_PROMPT)
        } catch (_: ActivityNotFoundException) {
            setError(getString(R.string.dictation_no_app), null)
        } catch (_: SecurityException) {
            setError(getString(R.string.dictation_permission), null)
        }
    }

    @Suppress("DEPRECATION", "OVERRIDE_DEPRECATION")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != DICTATE_PROMPT || resultCode == RESULT_CANCELED) return
        if (resultCode != RESULT_OK) {
            setError(getString(R.string.dictation_failed), null)
            return
        }
        val words = data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()?.trim()
        if (words.isNullOrEmpty()) return

        val before = prompt.text.toString()
        val separator = if (prompt.text.lastOrNull()?.isWhitespace() == false) " " else ""
        internalEdit = true
        prompt.append(separator + words)
        prompt.setSelection(prompt.length())
        internalEdit = false
        if (prompt.text.toString() != before) offerUndo(before)
    }

    private fun sendNewPrompt() {
        val text = prompt.text.toString()
        if (text.isNotBlank() && text.length <= maxPromptChars) {
            cancelAutoRetry()
            submitFromScreen(PendingRequest(text, UUID.randomUUID().toString(), System.currentTimeMillis(), reference = reference, serverUrl = server?.url, sessionId = store.memorySessionId()), replace = true)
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

    private fun startNetwork(connection: Server, request: PendingRequest) {
        pending = request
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
        val failed = request.copy(
            resume = false, retryable = retryable,
            autoRetry = autoRetryCapable,
            retryAttempt = if (autoRetryCapable) request.retryAttempt + 1 else request.retryAttempt,
        )
        persist({ store.savePending(failed, replace = false) }) { saved ->
            pending = if (saved) failed else restoredPending()
            val message = if (saved) errorText(error) else getString(R.string.request_status_save_failed)
            setError(message, error)
            render()
            if (saved && failed.autoRetry && failed.canRetry) {
                val baseDelay = minOf(2_000L shl minOf(failed.retryAttempt - 1, 4), 30_000L)
                val retryAfter = (failure?.retryAfterSeconds ?: 0) * 1_000L
                scheduleAutoRetry(failed, minOf(maxOf(baseDelay, retryAfter), 30_000L))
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
        (fragmentManager.findFragmentByTag(ReplyHistoryDialog.LIST) as? ReplyHistoryDialog)
            ?.updateRows(store.recentReplies())
        render()
        if (playWhenReady && !muted && pending == null) playReply(reply)
    }

    private fun playReply(reply: Answer) {
        if (wav(reply).isFile) {
            playWhenReady = false
            audio.play(wav(reply))
        } else {
            downloadSpeech(reply)
        }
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
            row.contentDescription = "${reading.label}: ${reading.detail}. $stateLabel"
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
        val removed = store.deleteReply(id)
        if (!removed) return false
        if (answer?.id == id) {
            answer = store.answer()
            if (answer == null) stopSpeech()
            if (reference != null && reference == answer?.reference()) reference = store.reference
            render()
        }
        return true
    }

    internal fun clearReplyHistory(): Boolean {
        if (!store.clearHistory()) {
            Toast.makeText(this, R.string.clear_history_failed, Toast.LENGTH_SHORT).show()
            return false
        }
        if (requestCall == null) stopSpeech()
        answer?.let { wav(it).delete() }
        answer = null
        reference = null
        render()
        return true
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
        send.isEnabled = requestCall == null && prompt.text.isNotBlank() && prompt.length() <= maxPromptChars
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
        updateAnimation()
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
                answer = store.answer()
                reference = store.reference
                pending = restoredPending()
                prompt.setText(store.draft)
                refreshPins()
                server = connection
                restoreFailed = false
                val cached = store.capabilities(connection.url)
                applyCapabilities(cached ?: ServerCapabilities.FALLBACK)
                renderedAnswerKey = null
                renderedLinksKey = null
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
                        val extra = caps.apiVersion?.let { version ->
                            " · " + (caps.gitSha?.take(7)?.let { sha ->
                                getString(R.string.server_version_sha, version, sha)
                            } ?: getString(R.string.server_version, version))
                        }.orEmpty()
                        report(base + extra)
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
        val shown = dialog
        shown.listView.setOnItemLongClickListener { _, _, which, _ ->
            val target = servers.getOrNull(which) ?: return@setOnItemLongClickListener false
            AlertDialog.Builder(this)
                .setTitle(R.string.delete_server_title)
                .setMessage(getString(R.string.delete_server_message, target))
                .setPositiveButton(R.string.delete_server) { _, _ ->
                    if (store.removeServer(target)) {
                        stopSpeech()
                        answer = store.answer()
                        reference = store.reference
                        pending = restoredPending()
                        prompt.setText(store.draft)
                        refreshPins()
                        server = runCatching { store.server() }.getOrNull()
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
        AlertDialog.Builder(this)
            .setTitle(R.string.help_about_title)
            .setMessage(message)
            .setNeutralButton(R.string.copy_serve_command) { _, _ ->
                getSystemService(ClipboardManager::class.java)
                    .setPrimaryClip(ClipData.newPlainText(getString(R.string.copy_serve_command), getString(R.string.serve_command)))
                Toast.makeText(this, R.string.serve_command_copied, Toast.LENGTH_SHORT).show()
            }
            .setPositiveButton(R.string.close, null)
            .show()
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
                    val request = pending
                    if (request != null && request.autoRetry && request.canRetry) {
                        scheduleAutoRetry(request, 0L)
                    }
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
            val current = pending ?: return@Runnable
            if (current.key != request.key || !current.autoRetry || !current.canRetry) return@Runnable
            if (current.expiresNow()) {
                pending = current.copy(autoRetry = false)
                setError(getString(R.string.request_failed), null)
                render()
                return@Runnable
            }
            if (online == false) return@Runnable
            val connection = server ?: return@Runnable
            if (current.serverUrl != connection.url) return@Runnable
            setProgress(getString(R.string.retrying_request))
            runRequest(current.copy(resume = true), replace = false)
        }
        retryRunnable = runnable
        if (delayMs <= 0L) main.post(runnable) else main.postDelayed(runnable, delayMs)
    }

    private fun cancelCalls() {
        requestCall?.cancel()
        audioCall?.cancel()
        cancelCall?.cancel()
        capabilitiesCall?.cancel()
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

    private fun applyInsets() {
        if (Build.VERSION.SDK_INT < 35) return
        findViewById<View>(R.id.screen).setOnApplyWindowInsetsListener { view, insets ->
            val safe = insets.getInsets(
                WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout() or WindowInsets.Type.ime()
            )
            view.setPadding(safe.left, safe.top, safe.right, safe.bottom)
            insets
        }
    }

    private companion object {
        val writer = Executors.newSingleThreadExecutor()
        var writesInFlight = 0 // main thread only
        const val CONNECTION_URL = "connection_url"
        const val DICTATE_PROMPT = 1
        const val MAX_PROMPT_CHARS = 4000
        const val MAX_AUTO_RETRIES = 5
        const val UNDO_TIMEOUT_MS = 6_000L
    }
}
