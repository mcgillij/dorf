package com.mcgillij.dorf

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.graphics.BitmapFactory
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognizerIntent
import android.text.Editable
import android.text.InputFilter
import android.text.TextWatcher
import android.view.LayoutInflater
import android.view.View
import android.view.WindowInsets
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ImageView
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import java.io.File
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
    private lateinit var stop: Button
    private lateinit var pet: ImageView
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
    private var settingsDialog: AlertDialog? = null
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

    private val stagePoll = object : Runnable {
        override fun run() {
            if (!visible) return
            val connection = server
            val id = pending?.id
            val waiting = requestCall
            if (connection != null && pending?.serverUrl == connection.url && id != null &&
                waiting != null && stageCall == null && !saving) {
                val call = ApiCall()
                stageCall = call
                runIo(call, { DorfApi(connection).requestStage(call, id) }) { result ->
                    stageCall = null
                    if (requestCall === waiting) {
                        val label = when (result.getOrNull()) {
                            "queued" -> R.string.queued
                            "working" -> R.string.working
                            "checking_services" -> R.string.checking_services
                            "checking_gpu" -> R.string.checking_gpu
                            else -> null
                        }
                        if (label != null) setStatus(getString(label))
                    }
                }
            }
            main.postDelayed(this, 2_000)
        }
    }

    private val animate = object : Runnable {
        override fun run() {
            if (!visible) return
            val sprite = when {
                audio.active -> 2
                requestCall != null -> 1
                else -> 0
            }
            val nextSprite = if (frame++ % 2 == 0) sprite else 0
            if (displayedSprite != nextSprite) {
                pet.setImageBitmap(sprites[nextSprite])
                displayedSprite = nextSprite
            }
            main.postDelayed(this, 200)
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
        prompt = findViewById(R.id.prompt)
        promptCounter = findViewById(R.id.prompt_counter)
        promptAction = findViewById(R.id.prompt_action)
        status = findViewById(R.id.status)
        answerView = findViewById(R.id.answer)
        send = findViewById(R.id.send)
        retry = findViewById(R.id.retry)
        replay = findViewById(R.id.replay)
        val readAloud = findViewById<Switch>(R.id.read_aloud)
        answerPanel = findViewById(R.id.answer_panel)
        answeredPrompt = findViewById(R.id.answered_prompt)
        stopWaiting = findViewById(R.id.stop_waiting)
        stop = findViewById(R.id.stop)
        pet = findViewById(R.id.pet)
        audio = PetAudio(this, ::render) { setStatus("The answer’s audio couldn’t be played.") }
        // Android's default EditText restoration is not scoped to the saved server.
        prompt.isSaveEnabled = false
        prompt.filters = arrayOf(InputFilter.LengthFilter(MAX_PROMPT_CHARS))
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
        stop.setOnClickListener { stopSpeech() }
        replay.setOnClickListener { answer?.let(::playReply) }
        findViewById<Button>(R.id.copy).setOnClickListener { answer?.let { copyReply(it.replyText()) } }
        findViewById<Button>(R.id.history).setOnClickListener {
            ReplyHistoryDialog().show(fragmentManager, ReplyHistoryDialog.LIST)
        }
        findViewById<Button>(R.id.remove_reference).setOnClickListener { setReference(null) }
        findViewById<Button>(R.id.follow_up).setOnClickListener { answer?.let { followUp(it) } }
        findViewById<Button>(R.id.pin_question).setOnClickListener { answer?.prompt?.let(::togglePin) }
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
        state?.getString(CONNECTION_URL)?.let { showSettings(it) } ?: offerLegacyDraft()
    }

    override fun onStart() {
        super.onStart()
        visible = true
        main.post(animate)
        main.post(stagePoll)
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
            .setTitle("Restore previous draft?")
            .setMessage("This draft has no saved server. Restore it for ${connection.url}?\n\n$text")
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
        pending?.takeIf { it.resume }?.let { runRequest(it) }
    }

    override fun onStop() {
        flushDraft()
        visible = false
        main.removeCallbacks(animate)
        main.removeCallbacks(stagePoll)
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
        settingsCall?.cancel()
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
            setStatus("No speech recognition app is available on this phone.")
        } catch (_: SecurityException) {
            setStatus("Check microphone access for your speech recognition app.")
        }
    }

    @Suppress("DEPRECATION", "OVERRIDE_DEPRECATION")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != DICTATE_PROMPT || resultCode == RESULT_CANCELED) return
        if (resultCode != RESULT_OK) {
            setStatus("Dictation failed. Check microphone access for your speech recognition app.")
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
        if (text.isNotBlank() && text.length <= MAX_PROMPT_CHARS) {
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
                .setTitle("Confirm previous server")
                .setMessage("This request has no saved server. Retry it with ${connection.url}?\n\n" +
                    preview.joinToString("\n\n"))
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
        setStatus(getString(if (request.id == null) R.string.sending else R.string.waiting))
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
        setStatus("Couldn’t save the request on this phone. Try again.")
        render()
    }

    private fun startNetwork(connection: Server, request: PendingRequest) {
        pending = request
        val call = ApiCall()
        requestCall = call
        render()
        runIo(call, { DorfApi(connection).advanceRequest(call, request) }) { result ->
            requestCall = null
            cancelStage()
            result.fold(
                onSuccess = { progress ->
                    when (progress) {
                        is RequestProgress.Acknowledged -> runRequest(progress.request)
                        is RequestProgress.Completed -> {
                            val reply = progress.answer.copy(prompt = request.prompt)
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
        val paused = request.copy(resume = false)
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
        val failed = request.copy(resume = false, retryable = retryable)
        persist({ store.savePending(failed, replace = false) }) { saved ->
            pending = if (saved) failed else restoredPending()
            setStatus(if (saved) errorText(error) else "Couldn’t save this request’s status.")
            render()
        }
    }

    private fun receiveAnswer(reply: Answer, saved: Boolean) {
        audioCall?.cancel()
        audioCall = null
        audio.stop()
        answer?.takeIf { it.id != reply.id }?.let { wav(it).delete() }
        answer = reply
        pending = restoredPending()
        setStatus(if (saved) "" else "This reply couldn’t be saved on this device.")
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
            setStatus("Couldn’t cache the answer’s audio.")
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
                setStatus(reason?.message ?: "Audio is unavailable. You can read the answer below.")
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
        reference = value
        store.reference = value
        render()
    }

    internal fun followUp(reply: Answer, row: ResultRow? = null) {
        setReference(reply.reference(row))
        prompt.requestFocus()
        findViewById<android.widget.ScrollView>(R.id.screen).smoothScrollTo(0, 0)
        getSystemService(InputMethodManager::class.java).showSoftInput(prompt, InputMethodManager.SHOW_IMPLICIT)
    }

    internal fun isPinned(question: String?) = question in pins

    internal fun togglePin(question: String) {
        fun save(values: List<String>) {
            store.savePins(values)
            refreshPins()
            render()
        }
        when {
            question in pins -> save(pins - question)
            pins.size < 3 -> save(pins + question)
            else -> AlertDialog.Builder(this).setTitle(R.string.replace_pin)
                .setItems(pins.toTypedArray()) { _, index ->
                    save(pins.toMutableList().apply { set(index, question) })
                }.setNegativeButton(android.R.string.cancel, null).show()
        }
    }

    private fun refreshPins() {
        pins = store.pinned()
        val strip = findViewById<LinearLayout>(R.id.pins)
        strip.removeAllViews()
        for (question in pins) {
            val button = Button(this, null, 0, R.style.PinnedQuestion).apply {
                text = question
                maxWidth = (200 * resources.displayMetrics.density).toInt()
                maxLines = 2
                ellipsize = android.text.TextUtils.TruncateAt.END
                setOnClickListener {
                    prompt.setText(question)
                    sendNewPrompt()
                }
                setOnLongClickListener {
                    AlertDialog.Builder(this@MainActivity).setMessage(question)
                        .setPositiveButton(R.string.unpin_question) { _, _ -> togglePin(question) }
                        .setNegativeButton(android.R.string.cancel, null).show()
                    true
                }
            }
            strip.addView(button)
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
            row.findViewById<View>(R.id.indicator).setBackgroundColor(getColor(if (reading.attention) R.color.gold else R.color.sage))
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

    private fun render() {
        val context = reference
        findViewById<View>(R.id.reference_panel).visibility = if (context == null) View.GONE else View.VISIBLE
        findViewById<TextView>(R.id.reference_label).text = context?.let { getString(R.string.reference_label, it.question) }
        findViewById<View>(R.id.pin_strip).visibility =
            if (prompt.text.isBlank() && context == null && pins.isNotEmpty() && requestCall == null) View.VISIBLE else View.GONE
        val pin = findViewById<Button>(R.id.pin_question)
        pin.visibility = if (answer?.prompt.isNullOrBlank()) View.GONE else View.VISIBLE
        pin.setText(if (isPinned(answer?.prompt)) R.string.unpin_question else R.string.pin_question)
        renderCard(answer)
        promptCounter.text = getString(R.string.prompt_counter, prompt.length(), MAX_PROMPT_CHARS)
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
        send.isEnabled = requestCall == null && prompt.text.isNotBlank() && prompt.length() <= MAX_PROMPT_CHARS
        retry.setText(when {
            samePrompt -> R.string.ask_again
            request?.id != null -> R.string.check_reply
            else -> R.string.retry_previous
        })
        stopWaiting.visibility = if (!saving && requestCall != null && request?.id != null) View.VISIBLE else View.GONE
        retry.visibility = if (requestCall == null && request?.canRetry == true) View.VISIBLE else View.GONE
        val text = answer?.text.orEmpty()
        if (answerView.text.toString() != text) answerView.text = text
        answerPanel.visibility = if (answer == null) View.GONE else View.VISIBLE
        answeredPrompt.text = answer?.prompt
        answeredPrompt.visibility = if (answer?.prompt == null) View.GONE else View.VISIBLE
        replay.isEnabled = answer != null && requestCall == null && audioCall == null &&
            (server != null || answer?.let { wav(it).isFile } == true)
        val canStop = audio.active || playWhenReady && (audioCall != null || requestCall != null)
        stop.visibility = if (canStop) View.VISIBLE else View.GONE
    }

    private fun showSettings(draftUrl: String? = null) {
        if (settingsDialog != null || requestCall != null) {
            if (requestCall != null) setStatus("Wait for the current reply before changing the connection.")
            return
        }
        val builder = AlertDialog.Builder(this)
        val fields = LayoutInflater.from(builder.context).inflate(R.layout.connection_fields, null)
        val url = fields.findViewById<EditText>(R.id.url)
        val feedback = fields.findViewById<TextView>(R.id.feedback)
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
        fun formChanged() {
            settingsCall?.cancel()
            settingsCall = null
            test.isEnabled = true
            feedback.visibility = View.GONE
        }
        val watcher = object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) = formChanged()
        }
        url.addTextChangedListener(watcher)
        formChanged()
        url.requestFocus()

        fun report(message: String) {
            feedback.text = message
            feedback.visibility = View.VISIBLE
        }
        fun proposed(): Server? = try {
            Server.fromInput(url.text.toString())
        } catch (error: IllegalArgumentException) {
            report(error.message.orEmpty())
            null
        }
        test.setOnClickListener {
            val connection = proposed() ?: return@setOnClickListener
            val call = ApiCall()
            settingsCall = call
            test.isEnabled = false
            report(getString(R.string.testing))
            runIo(call, { DorfApi(connection).checkConnection(call) }, requireVisible = false) { result ->
                settingsCall = null
                test.isEnabled = true
                report(result.fold({ getString(R.string.test_ok) }, ::errorText))
            }
        }
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val connection = proposed() ?: return@setOnClickListener
            flushDraft()
            val changedServer = store.serverUrl != connection.url
            if (runCatching { store.saveServer(connection) }.getOrNull() != true) {
                report(getString(R.string.save_failed))
                return@setOnClickListener
            }
            if (changedServer) {
                cancelCalls()
                stopSpeech()
                answer = store.answer()
                reference = store.reference
                pending = restoredPending()
                prompt.setText(store.draft)
                refreshPins()
            }
            server = connection
            restoreFailed = false
            dialog.dismiss()
            setStatus(getString(R.string.saved))
            render()
            val request = pending
            if (visible && request?.resume == true) runRequest(request)
        }
    }

    private fun cancelCalls() {
        requestCall?.cancel()
        audioCall?.cancel()
        cancelStage()
        requestCall = null
        audioCall = null
        saving = false
    }

    private fun cancelStage() {
        stageCall?.cancel()
        stageCall = null
    }

    private fun setStatus(message: String) {
        if (status.text.toString() != message) status.text = message
        status.visibility = if (message.isEmpty()) View.GONE else View.VISIBLE
    }

    private fun errorText(error: Throwable): String = when (error) {
        is ApiFailure -> error.message.orEmpty()
        is javax.net.ssl.SSLException -> "Couldn’t verify the server’s HTTPS certificate."
        else -> "Couldn’t reach the server. Check that Tailscale is connected."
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
        const val UNDO_TIMEOUT_MS = 6_000L
    }
}
