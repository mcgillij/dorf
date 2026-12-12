package com.mcgillij.dorf

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import java.io.File
import java.io.FileInputStream

internal class PetAudio(
    context: Context,
    private val onChange: () -> Unit,
    private val onError: () -> Unit,
) {
    private val manager = context.getSystemService(AudioManager::class.java)
    private val attributes = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()
    private val focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
        .setAudioAttributes(attributes)
        .setOnAudioFocusChangeListener { if (it < 0) stop() }
        .build()
    private var ownsFocus = false
    private var player: MediaPlayer? = null
    val active: Boolean get() = player != null

    fun play(file: File) {
        stop()
        if (manager.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            onError()
            return
        }
        ownsFocus = true
        val voice = MediaPlayer()
        player = voice
        try {
            voice.setAudioAttributes(attributes)
            FileInputStream(file).use { voice.setDataSource(it.fd) }
            voice.setOnPreparedListener { if (player === voice) voice.start() }
            voice.setOnCompletionListener { if (player === voice) stop() }
            voice.setOnErrorListener { _, _, extra ->
                if (player === voice) {
                    stop()
                    if (extra == MediaPlayer.MEDIA_ERROR_MALFORMED || extra == MediaPlayer.MEDIA_ERROR_UNSUPPORTED ||
                        extra == MediaPlayer.MEDIA_ERROR_IO) file.delete()
                    onError()
                }
                true
            }
            voice.prepareAsync()
            onChange()
        } catch (error: Exception) {
            stop()
            if (error is java.io.IOException || error is IllegalArgumentException) file.delete()
            onError()
        }
    }

    fun stop() {
        player?.release()
        player = null
        if (ownsFocus) manager.abandonAudioFocusRequest(focus)
        ownsFocus = false
        onChange()
    }
}
