package com.mcgillij.dorf

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.os.Build
import java.io.File

/**
 * Speech playback controller with pause/resume, seek, speed, audio focus and
 * noisy-headphone handling. The playback engine is isolated (Media3 ExoPlayer
 * at runtime, framework MediaPlayer as fallback/tests), while cache eviction
 * remains owned by the caller.
 */
internal class PetAudio(
    context: Context,
    private var onChange: () -> Unit,
    private var onError: () -> Unit,
) {
    private val appContext = context.applicationContext
    private val manager = appContext.getSystemService(AudioManager::class.java)
    private val attributes = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()
    private val focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
        .setAudioAttributes(attributes)
        .setOnAudioFocusChangeListener { change -> handleFocusChange(change) }
        .build()
    private var ownsFocus = false
    private var engine: PlaybackEngine? = null
    private var session: PlaybackSession? = null
    private var activeFlag = false
    private var paused = false
    private var pausedByFocus = false
    private var noisyRegistered = false
    private var title: String? = null
    var speed: Float = 1.0f
        private set
    val active: Boolean get() = activeFlag
    val isPaused: Boolean get() = activeFlag && paused
    val isPlaying: Boolean get() = activeFlag && !paused
    val durationMs: Int
        get() = engine?.durationMs?.coerceAtLeast(0) ?: 0
    val positionMs: Int
        get() = engine?.positionMs?.coerceAtLeast(0) ?: 0

    private val noisyReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == AudioManager.ACTION_AUDIO_BECOMING_NOISY) pause()
        }
    }

    private val playbackControls = object : PlaybackSession.Controls {
        override fun togglePlayback() { this@PetAudio.toggle() }
        override fun stopPlayback() { this@PetAudio.stop() }
        override fun seekTo(positionMs: Int) { this@PetAudio.seekTo(positionMs) }
    }

    /** Rebind callbacks after a configuration change reuses this controller. */
    fun setCallbacks(onChange: () -> Unit, onError: () -> Unit) {
        this.onChange = onChange
        this.onError = onError
        session?.let { current ->
            if (!activeFlag) current.cancel()
        }
    }

    fun setTitle(value: String?) {
        title = value
        session?.setTitle(value)
    }

    fun refreshSession() {
        updateSession()
    }

    fun play(file: File) {
        stop()
        if (manager.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            onError()
            return
        }
        ownsFocus = true
        activeFlag = true
        paused = false
        pausedByFocus = false
        val playback = PlaybackEngines.create(appContext, attributes)
        engine = playback
        val playbackSession = PlaybackSession(appContext, playbackControls).also {
            session = it
            it.setTitle(title)
            it.start()
        }
        try {
            playback.prepare(
                file = file,
                speed = speed,
                onPrepared = {
                    if (engine === playback) {
                        paused = false
                        updateSession()
                        onChange()
                    }
                },
                onCompletion = {
                    if (engine === playback) stop()
                },
                onError = { deleteFile ->
                    if (engine === playback) {
                        stop()
                        if (deleteFile) file.delete()
                        onError()
                    }
                },
            )
            registerNoisyReceiver()
            updateSession()
            playbackSession.setTitle(title)
            onChange()
        } catch (error: Exception) {
            stop()
            if (error is java.io.IOException || error is IllegalArgumentException) file.delete()
            onError()
        }
    }

    fun toggle() {
        if (isPaused) resume() else pause()
    }

    fun pause() {
        if (!activeFlag || paused) return
        engine?.pause()
        paused = true
        updateSession()
        onChange()
    }

    fun resume() {
        if (!activeFlag || !paused) return
        pausedByFocus = false
        engine?.applySpeed(speed)
        engine?.resume()
        paused = false
        updateSession()
        onChange()
    }

    fun seekTo(positionMillis: Int) {
        if (!activeFlag) return
        val target = positionMillis.coerceIn(0, durationMs.coerceAtLeast(0))
        engine?.seekTo(target)
        updateSession()
        onChange()
    }

    fun setSpeed(value: Float) {
        val bounded = value.coerceIn(0.5f, 3.0f)
        if (bounded == speed) return
        speed = bounded
        if (activeFlag && !paused) engine?.applySpeed(speed)
        updateSession()
        onChange()
    }

    private fun updateSession() {
        session?.update(paused, durationMs, positionMs, speed)
    }

    private fun handleFocusChange(change: Int) {
        when {
            change == AudioManager.AUDIOFOCUS_LOSS -> stop()
            change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT ||
                change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                if (activeFlag && !paused) {
                    engine?.pause()
                    paused = true
                    pausedByFocus = true
                    updateSession()
                    onChange()
                }
            }
            change.directionGain() -> {
                if (pausedByFocus && paused) {
                    pausedByFocus = false
                    resume()
                }
            }
        }
    }

    private fun Int.directionGain(): Boolean = this >= 0

    private fun registerNoisyReceiver() {
        if (noisyRegistered) return
        val filter = IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY)
        runCatching {
            if (Build.VERSION.SDK_INT >= 33) {
                appContext.registerReceiver(noisyReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
            } else {
                @Suppress("UnspecifiedRegisterReceiverFlag")
                appContext.registerReceiver(noisyReceiver, filter)
            }
            noisyRegistered = true
        }
    }

    private fun unregisterNoisyReceiver() {
        if (!noisyRegistered) return
        noisyRegistered = false
        runCatching { appContext.unregisterReceiver(noisyReceiver) }
    }

    fun stop() {
        val playback = engine
        engine = null
        activeFlag = false
        paused = false
        pausedByFocus = false
        playback?.release()
        unregisterNoisyReceiver()
        if (ownsFocus) manager.abandonAudioFocusRequest(focus)
        ownsFocus = false
        session?.cancel()
        session = null
        onChange()
    }

    fun release() = stop()
}
