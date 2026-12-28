package com.mcgillij.dorf

import android.content.Context
import android.net.Uri
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.exoplayer.ExoPlayer
import java.io.File

/**
 * Media3 ExoPlayer backend used on devices. The screen keeps its existing
 * audio-focus, noisy-headphone, cache-eviction and rotation behavior around it.
 */
internal class Media3PlaybackEngine(
    context: Context,
    attributes: android.media.AudioAttributes,
) : PlaybackEngine {
    private val player: ExoPlayer = ExoPlayer.Builder(context.applicationContext).build()
    private var preparedNotified = false
    private var pendingPrepared: (() -> Unit)? = null
    private var pendingCompletion: (() -> Unit)? = null
    private var pendingError: ((Boolean) -> Unit)? = null

    init {
        player.setAudioAttributes(
            androidx.media3.common.AudioAttributes.Builder()
                .setUsage(C.USAGE_MEDIA)
                .setContentType(C.AUDIO_CONTENT_TYPE_SPEECH)
                .build(),
            false,
        )
        player.setHandleAudioBecomingNoisy(false)
        player.addListener(object : Player.Listener {
            override fun onPlaybackStateChanged(state: Int) {
                when (state) {
                    Player.STATE_READY -> if (!preparedNotified) {
                        preparedNotified = true
                        pendingPrepared?.invoke()
                    }
                    Player.STATE_ENDED -> pendingCompletion?.invoke()
                    Player.STATE_IDLE, Player.STATE_BUFFERING -> Unit
                    else -> Unit
                }
            }

            override fun onPlayerError(error: PlaybackException) {
                pendingError?.invoke(true)
            }
        })
    }

    override fun prepare(
        file: File,
        speed: Float,
        onPrepared: () -> Unit,
        onCompletion: () -> Unit,
        onError: (deleteFile: Boolean) -> Unit,
    ) {
        pendingPrepared = onPrepared
        pendingCompletion = onCompletion
        pendingError = onError
        player.setMediaItem(MediaItem.fromUri(Uri.fromFile(file)))
        player.setPlaybackSpeed(speed)
        player.playWhenReady = true
        player.prepare()
    }

    override fun pause() {
        player.pause()
    }

    override fun resume() {
        player.play()
    }

    override fun seekTo(positionMs: Int) {
        player.seekTo(positionMs.toLong().coerceAtLeast(0L))
    }

    override fun applySpeed(speed: Float) {
        player.setPlaybackSpeed(speed)
    }

    override val durationMs: Int
        get() = player.duration.takeIf { it != C.TIME_UNSET && it > 0L }
            ?.coerceAtMost(Int.MAX_VALUE.toLong())?.toInt() ?: 0

    override val positionMs: Int
        get() = player.currentPosition.coerceAtLeast(0L).coerceAtMost(Int.MAX_VALUE.toLong()).toInt()

    override fun release() {
        pendingPrepared = null
        pendingCompletion = null
        pendingError = null
        runCatching { player.release() }
    }
}
