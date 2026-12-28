package com.mcgillij.dorf

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.graphics.drawable.Icon
import android.media.MediaMetadata
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Build

internal object PlaybackActions {
    const val ACTION_PLAY = "com.mcgillij.dorf.action.PLAYBACK_PLAY"
    const val ACTION_PAUSE = "com.mcgillij.dorf.action.PLAYBACK_PAUSE"
    const val ACTION_TOGGLE = "com.mcgillij.dorf.action.PLAYBACK_TOGGLE"
    const val ACTION_STOP = "com.mcgillij.dorf.action.PLAYBACK_STOP"
    @Volatile var handler: ((String) -> Unit)? = null
}

/** Receives notification action taps while the process that owns playback is alive. */
class PlaybackActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context?, intent: Intent?) {
        val action = intent?.action ?: return
        PlaybackActions.handler?.invoke(action)
    }
}

internal class PlaybackSession(
    context: Context,
    private val controls: Controls,
) {
    interface Controls {
        fun togglePlayback()
        fun stopPlayback()
        fun seekTo(positionMs: Int)
    }

    private val appContext = context.applicationContext
    private var session: MediaSession? = null
    private var active = false
    private var paused = false
    private var durationMs = 0
    private var positionMs = 0
    private var speed = 1.0f
    private var title: String = appContext.getString(R.string.playback_notification_title)

    fun setTitle(value: String?) {
        val next = value?.trim()?.takeIf { it.isNotEmpty() }
            ?: appContext.getString(R.string.playback_notification_title)
        if (next == title) return
        title = next
        if (active) update(paused, durationMs, positionMs, speed)
    }

    fun start() {
        active = true
        PlaybackActions.handler = { action ->
            when (action) {
                PlaybackActions.ACTION_PLAY -> if (paused) controls.togglePlayback()
                PlaybackActions.ACTION_PAUSE -> if (!paused) controls.togglePlayback()
                PlaybackActions.ACTION_TOGGLE -> controls.togglePlayback()
                PlaybackActions.ACTION_STOP -> controls.stopPlayback()
            }
        }
        runCatching {
            ReplyNotifier.ensureChannels(appContext)
            ensureSession()
        }
    }

    fun update(paused: Boolean, durationMs: Int, positionMs: Int, speed: Float) {
        this.paused = paused
        this.durationMs = durationMs
        this.positionMs = positionMs
        this.speed = speed
        if (!active) return
        runCatching {
            val current = ensureSession() ?: return
            val state = PlaybackState.Builder()
                .setActions(
                    PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or
                        PlaybackState.ACTION_PLAY_PAUSE or PlaybackState.ACTION_STOP or
                        PlaybackState.ACTION_SEEK_TO
                )
                .setState(
                    if (paused) PlaybackState.STATE_PAUSED else PlaybackState.STATE_PLAYING,
                    positionMs.coerceAtLeast(0).toLong(), speed.coerceAtLeast(0.1f),
                )
                .build()
            current.setPlaybackState(state)
            current.setMetadata(
                MediaMetadata.Builder()
                    .putString(MediaMetadata.METADATA_KEY_TITLE, title)
                    .putLong(MediaMetadata.METADATA_KEY_DURATION, durationMs.coerceAtLeast(0).toLong())
                    .build()
            )
            val manager = appContext.getSystemService(NotificationManager::class.java) ?: return
            manager.notify(ReplyNotifier.NOTIFICATION_PLAYBACK, buildNotification(current))
        }
    }

    private fun ensureSession(): MediaSession? {
        session?.let { return it }
        val created = MediaSession(appContext, "DorfPlayback")
        created.setCallback(object : MediaSession.Callback() {
            override fun onPlay() = if (paused) controls.togglePlayback() else Unit
            override fun onPause() = if (!paused) controls.togglePlayback() else Unit
            override fun onStop() = controls.stopPlayback()
            override fun onSeekTo(pos: Long) = controls.seekTo(pos.toInt())
        })
        created.isActive = true
        session = created
        return created
    }

    private fun buildNotification(current: MediaSession): Notification {
        val open = PendingIntent.getActivity(
            appContext, 9, ReplyNotifier.openAppIntent(appContext),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        fun action(code: Int, action: String, labelRes: Int): Notification.Action {
            val intent = Intent(appContext, PlaybackActionReceiver::class.java).setAction(action)
            val pending = PendingIntent.getBroadcast(
                appContext, code, intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            return Notification.Action.Builder(
                Icon.createWithResource(appContext, android.R.drawable.ic_media_play),
                appContext.getString(labelRes), pending,
            ).build()
        }
        val primary = if (paused) {
            action(11, PlaybackActions.ACTION_TOGGLE, R.string.playback_resume)
        } else {
            action(12, PlaybackActions.ACTION_TOGGLE, R.string.playback_pause)
        }
        val stop = action(13, PlaybackActions.ACTION_STOP, R.string.stop)
        val style = Notification.MediaStyle()
            .setMediaSession(current.sessionToken)
            .setShowActionsInCompactView(0, 1)
        val builder = Notification.Builder(appContext, ReplyNotifier.CHANNEL_PLAYBACK)
            .setSmallIcon(R.drawable.ic_stat_dorf)
            .setContentTitle(title)
            .setContentText(appContext.getString(R.string.playback_notification_text))
            .setContentIntent(open)
            .setStyle(style)
            .setOngoing(!paused)
            .setOnlyAlertOnce(true)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setCategory(Notification.CATEGORY_TRANSPORT)
            .addAction(primary)
            .addAction(stop)
        if (Build.VERSION.SDK_INT >= 31) {
            builder.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
        }
        return builder.build()
    }

    fun cancel() {
        active = false
        val manager = appContext.getSystemService(NotificationManager::class.java)
        runCatching { manager?.cancel(ReplyNotifier.NOTIFICATION_PLAYBACK) }
        val current = session
        session = null
        runCatching {
            current?.isActive = false
            current?.release()
        }
        if (PlaybackActions.handler != null) PlaybackActions.handler = null
    }
}
