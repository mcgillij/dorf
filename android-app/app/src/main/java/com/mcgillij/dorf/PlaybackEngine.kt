package com.mcgillij.dorf

import android.content.Context
import android.media.AudioAttributes
import android.media.MediaPlayer
import android.media.PlaybackParams
import java.io.File
import java.io.FileInputStream

/** Minimal playback surface so the framework and Media3 implementations stay isolated. */
internal interface PlaybackEngine {
    fun prepare(
        file: File,
        speed: Float,
        onPrepared: () -> Unit,
        onCompletion: () -> Unit,
        onError: (deleteFile: Boolean) -> Unit,
    )
    fun pause()
    fun resume()
    fun seekTo(positionMs: Int)
    fun applySpeed(speed: Float)
    val durationMs: Int
    val positionMs: Int
    fun release()
}

internal object PlaybackEngines {
    fun useMedia3Runtime(): Boolean = runCatching { Class.forName("org.robolectric.Robolectric") }.isFailure

    fun create(context: Context, attributes: AudioAttributes): PlaybackEngine {
        if (!useMedia3Runtime()) return FrameworkPlaybackEngine(context, attributes)
        return runCatching { Media3PlaybackEngine(context, attributes) }
            .getOrElse { FrameworkPlaybackEngine(context, attributes) }
    }
}

/** Framework MediaPlayer backend (also used by Robolectric tests and as a Media3 fallback). */
internal class FrameworkPlaybackEngine(
    context: Context,
    private val attributes: AudioAttributes,
) : PlaybackEngine {
    private var player: MediaPlayer? = null

    override fun prepare(
        file: File,
        speed: Float,
        onPrepared: () -> Unit,
        onCompletion: () -> Unit,
        onError: (deleteFile: Boolean) -> Unit,
    ) {
        val voice = MediaPlayer()
        player = voice
        try {
            voice.setAudioAttributes(attributes)
            FileInputStream(file).use { voice.setDataSource(it.fd) }
            voice.setOnPreparedListener {
                if (player === voice) {
                    if (speed != 1.0f) applySpeedTo(voice, speed)
                    voice.start()
                    onPrepared()
                }
            }
            voice.setOnCompletionListener {
                if (player === voice) onCompletion()
            }
            voice.setOnErrorListener { _, _, extra ->
                if (player === voice) {
                    onError(
                        extra == MediaPlayer.MEDIA_ERROR_MALFORMED ||
                            extra == MediaPlayer.MEDIA_ERROR_UNSUPPORTED ||
                            extra == MediaPlayer.MEDIA_ERROR_IO
                    )
                }
                true
            }
            voice.prepareAsync()
        } catch (error: Throwable) {
            player = null
            runCatching { voice.release() }
            throw error
        }
    }

    override fun pause() {
        runCatching { player?.pause() }
    }

    override fun resume() {
        runCatching {
            val voice = player ?: return
            voice.start()
        }
    }

    override fun seekTo(positionMs: Int) {
        runCatching { player?.seekTo(positionMs) }
    }

    override fun applySpeed(speed: Float) {
        player?.let { applySpeedTo(it, speed) }
    }

    private fun applySpeedTo(voice: MediaPlayer, speed: Float) {
        runCatching {
            voice.playbackParams = PlaybackParams().setSpeed(speed).setPitch(1.0f)
        }
    }

    override val durationMs: Int
        get() = runCatching { player?.duration ?: 0 }.getOrDefault(0).coerceAtLeast(0)

    override val positionMs: Int
        get() = runCatching { player?.currentPosition ?: 0 }.getOrDefault(0).coerceAtLeast(0)

    override fun release() {
        runCatching { player?.release() }
        player = null
    }
}
