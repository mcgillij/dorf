package com.mcgillij.dorf

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import android.media.PlaybackParams
import android.os.Build
import java.io.File
import java.io.FileInputStream

/**
 * Small framework-only speech player with pause/resume, seek, speed and audio
 * focus/noisy handling. The caller owns cache eviction; media errors still
 * remove a corrupt cached WAV once.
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
    private var player: MediaPlayer? = null
    private var paused = false
    private var pausedByFocus = false
    private var noisyRegistered = false
    var speed: Float = 1.0f
        private set
    val active: Boolean get() = player != null
    val isPaused: Boolean get() = player != null && paused
    val isPlaying: Boolean get() = player != null && !paused
    val durationMs: Int
        get() = runCatching { player?.duration ?: 0 }.getOrDefault(0).coerceAtLeast(0)
    val positionMs: Int
        get() = runCatching { player?.currentPosition ?: 0 }.getOrDefault(0).coerceAtLeast(0)

    private val noisyReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == AudioManager.ACTION_AUDIO_BECOMING_NOISY) pause()
        }
    }

    /** Rebind callbacks after a configuration change reuses this controller. */
    fun setCallbacks(onChange: () -> Unit, onError: () -> Unit) {
        this.onChange = onChange
        this.onError = onError
    }

    fun play(file: File) {
        stop()
        if (manager.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            onError()
            return
        }
        ownsFocus = true
        val voice = MediaPlayer()
        player = voice
        paused = false
        pausedByFocus = false
        try {
            voice.setAudioAttributes(attributes)
            FileInputStream(file).use { voice.setDataSource(it.fd) }
            voice.setOnPreparedListener {
                if (player === voice) {
                    if (speed != 1.0f) applySpeed(voice)
                    voice.start()
                    paused = false
                    onChange()
                }
            }
            voice.setOnCompletionListener {
                if (player === voice) {
                    stop()
                }
            }
            voice.setOnErrorListener { _, _, extra ->
                if (player === voice) {
                    stop()
                    if (extra == MediaPlayer.MEDIA_ERROR_MALFORMED || extra == MediaPlayer.MEDIA_ERROR_UNSUPPORTED ||
                        extra == MediaPlayer.MEDIA_ERROR_IO
                    ) file.delete()
                    onError()
                }
                true
            }
            voice.prepareAsync()
            registerNoisyReceiver()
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
        val voice = player ?: return
        if (paused) return
        runCatching { voice.pause() }
        paused = true
        onChange()
    }

    fun resume() {
        val voice = player ?: return
        if (!paused) return
        pausedByFocus = false
        runCatching {
            applySpeed(voice)
            voice.start()
        }
        paused = false
        onChange()
    }

    fun seekTo(positionMillis: Int) {
        val voice = player ?: return
        val target = positionMillis.coerceIn(0, durationMs.coerceAtLeast(0))
        runCatching { voice.seekTo(target) }
        onChange()
    }

    fun setSpeed(value: Float) {
        val bounded = value.coerceIn(0.5f, 3.0f)
        if (bounded == speed) return
        speed = bounded
        val voice = player
        if (voice != null && !paused) applySpeed(voice)
        onChange()
    }

    private fun applySpeed(voice: MediaPlayer) {
        runCatching {
            val params = PlaybackParams().setSpeed(speed).setPitch(1.0f)
            voice.playbackParams = params
        }
    }

    private fun handleFocusChange(change: Int) {
        when {
            change == AudioManager.AUDIOFOCUS_LOSS -> stop()
            change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT ||
                change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> {
                if (player != null && !paused) {
                    runCatching { player?.pause() }
                    paused = true
                    pausedByFocus = true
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
        player?.release()
        player = null
        paused = false
        pausedByFocus = false
        unregisterNoisyReceiver()
        if (ownsFocus) manager.abandonAudioFocusRequest(focus)
        ownsFocus = false
        onChange()
    }

    fun release() = stop()
}
