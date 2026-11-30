package com.mcgillij.dorf

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Intent
import android.graphics.BitmapFactory
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognizerIntent
import android.text.InputType
import android.text.TextWatcher
import android.text.Editable
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import java.io.File
import java.util.UUID
import java.util.concurrent.Executors

class MainActivity : Activity() {
    private val main = Handler(Looper.getMainLooper())
    private val workers = Executors.newFixedThreadPool(4)
    private lateinit var store: PetStore
    private lateinit var audio: PetAudio
    private lateinit var prompt: EditText
    private lateinit var status: TextView
    private lateinit var answerView: TextView
    private lateinit var send: Button
    private lateinit var retry: Button
    private lateinit var replay: Button
    private lateinit var mute: Button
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
    private var pending: PendingRequest? = null
    private var answer: Answer? = null
    private var requestCall: ApiCall? = null
    private var audioCall: ApiCall? = null
    private var avatarCall: ApiCall? = null
    private var settingsCall: ApiCall? = null
    private var settingsDialog: AlertDialog? = null
    private var muted = false
    private var playWhenReady = false
    private var remoteState = "idle"
    private var frame = 0

    private val avatarPoll = object : Runnable {
        override fun run() {
            if (!visible) return
            val connection = server
            if (connection != null && avatarCall == null) {
                val call = ApiCall()
                avatarCall = call
                runIo(call, { DorfApi(connection).avatarState(call) }) { result ->
                    avatarCall = null
                    result.onSuccess { remoteState = it }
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
                remoteState == "talking" -> 2
                remoteState == "thinking" || remoteState == "drawing" -> 1
                else -> 0
            }
            pet.setImageBitmap(sprites[if (frame++ % 2 == 0) sprite else 0])
            main.postDelayed(this, 200)
        }
    }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        setContentView(R.layout.activity_main)
        applyInsets()
        store = PetStore(this)
        server = runCatching { store.server() }.getOrNull()
        pending = store.pending()
        answer = store.answer()
        muted = store.muted
        prompt = findViewById(R.id.prompt)
        status = findViewById(R.id.status)
        answerView = findViewById(R.id.answer)
        send = findViewById(R.id.send)
        retry = findViewById(R.id.retry)
        replay = findViewById(R.id.replay)
        mute = findViewById(R.id.mute)
        stop = findViewById(R.id.stop)
        pet = findViewById(R.id.pet)
        audio = PetAudio(this, ::render) { setStatus("The answer’s audio couldn’t be played.") }
        prompt.setText(store.draft)
        prompt.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(value: Editable?) {
                store.draft = value.toString()
                render()
            }
        })
        findViewById<Button>(R.id.settings).setOnClickListener { showSettings() }
        findViewById<Button>(R.id.dictate).setOnClickListener { dictatePrompt() }
        send.setOnClickListener { sendPrompt() }
        retry.setOnClickListener { pending?.let { runRequest(it.copy(resume = true)) } }
        mute.setOnClickListener {
            muted = !muted
            store.muted = muted
            if (muted) stopSpeech() else render()
        }
        stop.setOnClickListener { stopSpeech() }
        replay.setOnClickListener {
            val saved = answer
            if (!muted && saved != null) {
                if (wav(saved).isFile) audio.play(wav(saved)) else downloadSpeech(saved, true)
            }
        }
        setStatus(if (server == null) "Set up your server in Connection." else "")
        render()
        if (state?.getBoolean(CONNECTION_OPEN) == true) showSettings()
    }

    override fun onStart() {
        super.onStart()
        visible = true
        main.post(animate)
        main.post(avatarPoll)
        val request = pending
        if (server != null && request != null && request.resume) runRequest(request)
    }

    override fun onStop() {
        visible = false
        main.removeCallbacks(animate)
        main.removeCallbacks(avatarPoll)
        cancelCalls()
        stopSpeech()
        super.onStop()
    }

    override fun onSaveInstanceState(state: Bundle) {
        super.onSaveInstanceState(state)
        state.putBoolean(CONNECTION_OPEN, settingsDialog?.isShowing == true)
    }

    override fun onDestroy() {
        settingsCall?.cancel()
        settingsDialog?.dismiss()
        workers.shutdown()
        super.onDestroy()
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

        val separator = if (prompt.text.lastOrNull()?.isWhitespace() == false) " " else ""
        prompt.append(separator + words)
        prompt.setSelection(prompt.length())
    }

    private fun sendPrompt() {
        val text = prompt.text.toString()
        if (text.isBlank() || requestCall != null) return
        if (server == null) {
            showSettings()
            return
        }
        audioCall?.cancel()
        audioCall = null
        audio.stop()
        playWhenReady = !muted
        runRequest(PendingRequest(text, UUID.randomUUID().toString(), System.currentTimeMillis()))
    }

    private fun runRequest(request: PendingRequest) {
        if (requestCall != null || !request.retryable) return
        val connection = server ?: return
        if (!store.savePending(request)) {
            setStatus("Couldn’t save the request on this phone. Try again.")
            return
        }
        pending = request
        val call = ApiCall()
        requestCall = call
        val api = DorfApi(connection)
        setStatus(if (request.id == null) "Sending prompt…" else "Waiting for reply…")
        render()
        runIo(call, { api.advanceRequest(call, request) }) { result ->
            requestCall = null
            result.fold(
                onSuccess = { progress ->
                    when (progress) {
                        is RequestProgress.Acknowledged -> runRequest(progress.request)
                        is RequestProgress.Completed -> receiveAnswer(progress.answer)
                    }
                },
                onFailure = { failRequest(request, it) },
            )
        }
    }

    private fun failRequest(request: PendingRequest, error: Throwable) {
        pending = request.copy(resume = false, retryable = (error as? ApiFailure)?.retryable ?: true)
            .also { store.savePending(it) }
        setStatus(errorText(error))
        render()
    }

    private fun receiveAnswer(reply: Answer) {
        audioCall?.cancel()
        audioCall = null
        audio.stop()
        answer?.takeIf { it.id != reply.id }?.let { wav(it).delete() }
        answer = reply
        pending = null
        store.saveAnswer(reply)
        setStatus("")
        downloadSpeech(reply, playWhenReady)
    }

    private fun downloadSpeech(reply: Answer, play: Boolean) {
        val connection = server ?: return
        if (audioCall != null || answer?.id != reply.id) return
        val call = ApiCall()
        audioCall = call
        playWhenReady = play && !muted
        render()
        val staging = runCatching { File.createTempFile("speech-", ".tmp", cacheDir) }.getOrNull()
        if (staging == null) {
            audioCall = null
            setStatus("Couldn’t cache the answer’s audio.")
            render()
            return
        }
        runIo(
            call, { DorfApi(connection).fetchSpeech(call, reply.id, staging) },
            discard = { staging.delete() },
        ) { result ->
            audioCall = null
            val ready = result.getOrNull() == true && staging.renameTo(wav(reply))
            staging.delete()
            val autoplay = playWhenReady && !muted
            playWhenReady = false
            if (ready && autoplay) audio.play(wav(reply))
            if (!ready && requestCall == null) setStatus("Audio is unavailable. You can read the answer below.")
            render()
        }
    }

    private fun stopSpeech() {
        playWhenReady = false
        audio.stop()
    }

    private fun wav(reply: Answer) = File(cacheDir, "dorf-${reply.id}.wav")

    private fun render() {
        val request = pending
        val samePrompt = request != null && request.prompt == prompt.text.toString()
        send.text = if (samePrompt) "Ask again" else "Send"
        send.isEnabled = requestCall == null && prompt.text.isNotBlank()
        retry.text = if (samePrompt) "Retry" else "Retry previous"
        retry.visibility = if (request?.retryable == true && request.resume.not()) View.VISIBLE else View.GONE
        retry.isEnabled = requestCall == null
        val text = answer?.text.orEmpty()
        if (answerView.text.toString() != text) answerView.text = text
        answerView.visibility = if (answer == null) View.GONE else View.VISIBLE
        replay.isEnabled = !muted && answer != null && audioCall == null
        stop.isEnabled = audio.active || playWhenReady && (audioCall != null || requestCall != null)
        mute.text = if (muted) "Unmute" else "Mute"
    }

    private fun showSettings() {
        if (settingsDialog != null || requestCall != null) {
            if (requestCall != null) setStatus("Wait for the current reply before changing the connection.")
            return
        }
        val fields = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val inset = (24 * resources.displayMetrics.density).toInt()
            setPadding(inset, inset / 2, inset, 0)
        }
        val url = EditText(this).apply {
            hint = "HTTPS server URL"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setText(store.serverUrl.ifBlank { getString(R.string.default_server_url) })
        }
        val token = EditText(this).apply {
            hint = "Pet API token"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
            setText(server?.token.orEmpty())
        }
        fields.addView(url)
        fields.addView(token)
        val feedback = TextView(this)
        fields.addView(feedback)
        val dialog = AlertDialog.Builder(this).setTitle("Connection")
            .setView(fields).setNegativeButton("Cancel", null)
            .setPositiveButton("Test & save", null).create()
        settingsDialog = dialog
        dialog.setOnDismissListener {
            settingsCall?.cancel()
            settingsCall = null
            settingsDialog = null
        }
        token.requestFocus()
        dialog.show()
        val save = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
        save.setOnClickListener {
            val proposed = try {
                Server.fromInput(url.text.toString(), token.text.toString())
            } catch (error: IllegalArgumentException) {
                feedback.text = error.message
                return@setOnClickListener
            }
            save.isEnabled = false
            feedback.text = "Checking the server…"
            val call = ApiCall()
            settingsCall = call
            runIo(call, { DorfApi(proposed).checkConnection(call) }, requireVisible = false) { result ->
                settingsCall = null
                if (result.isFailure) {
                    feedback.text = errorText(result.exceptionOrNull()!!)
                    save.isEnabled = true
                    return@runIo
                }
                if (runCatching { store.saveServer(proposed) }.getOrNull() != true) {
                    feedback.text = "Couldn’t save the connection on this phone."
                    save.isEnabled = true
                    return@runIo
                }
                if (server?.url != proposed.url) {
                    cancelCalls()
                    stopSpeech()
                    answer?.let { wav(it).delete() }
                    answer = null
                    pending = null
                    remoteState = "idle"
                }
                server = proposed
                dialog.dismiss()
                setStatus("Connected.")
                render()
            }
        }
    }

    private fun cancelCalls() {
        requestCall?.cancel()
        audioCall?.cancel()
        avatarCall?.cancel()
        requestCall = null
        audioCall = null
        avatarCall = null
    }

    private fun setStatus(message: String) {
        status.text = message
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
        const val CONNECTION_OPEN = "connection_open"
        const val DICTATE_PROMPT = 1
    }
}
