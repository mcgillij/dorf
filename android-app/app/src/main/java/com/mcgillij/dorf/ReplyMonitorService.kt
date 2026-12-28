package com.mcgillij.dorf

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import java.io.InterruptedIOException
import java.util.concurrent.Executors

internal object ReplyNotifier {
    const val CHANNEL_REPLY = "reply_ready"
    const val CHANNEL_WAITING = "reply_waiting"
    const val CHANNEL_PLAYBACK = "playback"
    const val NOTIFICATION_WAITING = 1001
    const val NOTIFICATION_REPLY = 1002
    const val NOTIFICATION_PLAYBACK = 1003

    fun ensureChannels(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java) ?: return
        if (manager.getNotificationChannel(CHANNEL_REPLY) == null) {
            manager.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_REPLY,
                    context.getString(R.string.notification_channel_replies),
                    NotificationManager.IMPORTANCE_DEFAULT,
                ).apply {
                    description = context.getString(R.string.notification_channel_replies_description)
                }
            )
        }
        if (manager.getNotificationChannel(CHANNEL_WAITING) == null) {
            manager.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_WAITING,
                    context.getString(R.string.notification_channel_waiting),
                    NotificationManager.IMPORTANCE_LOW,
                ).apply {
                    description = context.getString(R.string.notification_channel_waiting_description)
                    setShowBadge(false)
                }
            )
        }
        if (manager.getNotificationChannel(CHANNEL_PLAYBACK) == null) {
            manager.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_PLAYBACK,
                    context.getString(R.string.notification_channel_playback),
                    NotificationManager.IMPORTANCE_LOW,
                ).apply {
                    description = context.getString(R.string.notification_channel_playback_description)
                    setShowBadge(false)
                }
            )
        }
    }

    fun openAppIntent(context: Context): Intent =
        Intent(context, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        }

    fun openReplyIntent(context: Context, serverUrl: String, replyId: String): Intent =
        openAppIntent(context).apply {
            action = MainActivity.ACTION_OPEN_REPLY
            putExtra(MainActivity.EXTRA_SERVER_URL, serverUrl)
            putExtra(MainActivity.EXTRA_REPLY_ID, replyId)
        }

    private fun pendingIntent(context: Context, requestCode: Int, intent: Intent): PendingIntent =
        PendingIntent.getActivity(
            context,
            requestCode,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

    fun waitingNotification(context: Context, prompt: String): Notification {
        ensureChannels(context)
        val text = prompt.trim().ifEmpty { context.getString(R.string.waiting) }
        return Notification.Builder(context, CHANNEL_WAITING)
            .setSmallIcon(R.drawable.ic_stat_dorf)
            .setContentTitle(context.getString(R.string.notification_waiting_title))
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setCategory(Notification.CATEGORY_PROGRESS)
            .setContentIntent(pendingIntent(context, 0, openAppIntent(context)))
            .build()
    }

    fun replyNotification(context: Context, answer: Answer, serverUrl: String): Notification {
        ensureChannels(context)
        val text = answer.text.trim()
        return Notification.Builder(context, CHANNEL_REPLY)
            .setSmallIcon(R.drawable.ic_stat_dorf)
            .setContentTitle(context.getString(R.string.notification_reply_title))
            .setContentText(text.take(160))
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setAutoCancel(true)
            .setCategory(Notification.CATEGORY_MESSAGE)
            .setContentIntent(pendingIntent(context, 1, openReplyIntent(context, serverUrl, answer.id)))
            .addAction(
                Notification.Action.Builder(
                    null,
                    context.getString(R.string.notification_reply_open),
                    pendingIntent(context, 1, openReplyIntent(context, serverUrl, answer.id)),
                ).build()
            )
            .build()
    }

    fun notifyReply(context: Context, answer: Answer, serverUrl: String) {
        val manager = context.getSystemService(NotificationManager::class.java) ?: return
        runCatching { manager.notify(NOTIFICATION_REPLY, replyNotification(context, answer, serverUrl)) }
    }

    /** Clear waiting and ready notifications once the app is opened. */
    fun cancelAll(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java) ?: return
        manager.cancel(NOTIFICATION_WAITING)
        manager.cancel(NOTIFICATION_REPLY)
    }
}

internal sealed interface BackgroundPollResult {
    data class Ready(val answer: Answer) : BackgroundPollResult
    data object Waiting : BackgroundPollResult
    data object Finished : BackgroundPollResult
    data object NoPending : BackgroundPollResult
}

/**
 * One polling step shared by the background service and unit tests. The
 * existing server contract is used unchanged: unified state when advertised,
 * otherwise the long-poll answer endpoint.
 */
internal object BackgroundReplyPoller {
    fun pollOnce(context: Context, serverUrl: String, requestKey: String, call: ApiCall): BackgroundPollResult {
        val store = PetStore(context)
        if (store.serverUrl != serverUrl) return BackgroundPollResult.NoPending
        val request = store.pendingByKey(requestKey) ?: return BackgroundPollResult.NoPending
        if (!request.resume || request.id == null || request.expiresNow()) {
            return BackgroundPollResult.NoPending
        }
        val server = runCatching { store.server() }.getOrNull() ?: Server(serverUrl)
        val api = DorfApi(server)
        val capabilities = store.capabilities(serverUrl) ?: ServerCapabilities.FALLBACK
        val answer = try {
            if (capabilities.unifiedStages) {
                val state = api.requestState(call, request.id)
                if (state.cancelled || state.stage == "cancelled" || state.stage == "failed") {
                    return BackgroundPollResult.Finished
                }
                if (!state.resultReady && !state.resultAvailable && state.stage != "ready") {
                    return BackgroundPollResult.Waiting
                }
                api.fetchAnswer(call, request.id)
            } else {
                api.fetchAnswer(call, request.id)
            }
        } catch (error: Throwable) {
            if (call.cancelled || error is InterruptedIOException) return BackgroundPollResult.NoPending
            val failure = error as? ApiFailure
            if (failure != null && !failure.retryable) return BackgroundPollResult.Finished
            return BackgroundPollResult.Waiting
        }
        val reply = answer.copy(
            prompt = request.prompt,
            savedAt = System.currentTimeMillis(),
            threadId = request.threadId?.takeUnless { it == "main" },
            promptAttachmentCount = request.attachments.size,
        )
        return if (store.saveAnswer(reply, request)) {
            BackgroundPollResult.Ready(reply)
        } else {
            BackgroundPollResult.Finished
        }
    }

    /** First accepted request in the outbox that can still be polled in the background. */
    fun nextResumable(context: Context, serverUrl: String): PendingRequest? {
        val store = PetStore(context)
        if (store.serverUrl != serverUrl) return null
        return store.outbox().firstOrNull { request ->
            request.resume && request.id != null && !request.expiresNow() && request.serverUrl == serverUrl
        }
    }
}

/** Polls one saved pending request while the UI is hidden and notifies on completion. */
class ReplyMonitorService : Service() {
    private val main = Handler(Looper.getMainLooper())
    private var executor = Executors.newSingleThreadExecutor()
    private var call: ApiCall? = null
    @Volatile private var destroyed = false
    @Volatile private var generation = 0

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ReplyNotifier.ensureChannels(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent == null || intent.action == ACTION_STOP) {
            finish()
            return START_NOT_STICKY
        }
        val serverUrl = intent.getStringExtra(EXTRA_SERVER_URL)
        val key = intent.getStringExtra(EXTRA_REQUEST_KEY)
        val prompt = intent.getStringExtra(EXTRA_PROMPT).orEmpty()
        if (serverUrl.isNullOrBlank() || key.isNullOrBlank()) {
            finish()
            return START_NOT_STICKY
        }
        if (!startForegroundCompat(ReplyNotifier.waitingNotification(this, prompt))) {
            finish()
            return START_NOT_STICKY
        }
        call?.cancel()
        executor.shutdownNow()
        val activeGeneration = ++generation
        val activeCall = ApiCall()
        call = activeCall
        val worker = Executors.newSingleThreadExecutor()
        executor = worker
        worker.execute { pollLoop(serverUrl, key, activeCall, activeGeneration) }
        return START_NOT_STICKY
    }

    private fun pollLoop(serverUrl: String, initialKey: String, activeCall: ApiCall, activeGeneration: Int) {
        var key = initialKey
        var delayMs = 1_500L
        try {
            while (!destroyed && !activeCall.cancelled) {
                when (val result = BackgroundReplyPoller.pollOnce(this, serverUrl, key, activeCall)) {
                    is BackgroundPollResult.Ready -> {
                        ReplyNotifier.notifyReply(this, result.answer, serverUrl)
                        val next = BackgroundReplyPoller.nextResumable(this, serverUrl)
                        if (next == null || next.key == key) break
                        key = next.key
                        delayMs = 1_500L
                        updateWaitingNotification(next.prompt, PetStore(this).outbox().size)
                    }
                    BackgroundPollResult.NoPending, BackgroundPollResult.Finished -> break
                    BackgroundPollResult.Waiting -> {
                        Thread.sleep(delayMs)
                        delayMs = minOf(delayMs * 2, 8_000L)
                    }
                }
            }
        } catch (_: InterruptedException) {
            // Service is stopping.
        } finally {
            main.post { if (activeGeneration == generation) finish() }
        }
    }

    private fun updateWaitingNotification(prompt: String, queued: Int) {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val text = if (queued > 1) getString(R.string.notification_waiting_queue, queued, prompt.trim()) else prompt.trim()
        val notification = ReplyNotifier.waitingNotification(this, text)
        runCatching {
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(
                    ReplyNotifier.NOTIFICATION_WAITING, notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
                )
            } else {
                startForeground(ReplyNotifier.NOTIFICATION_WAITING, notification)
            }
            manager.notify(ReplyNotifier.NOTIFICATION_WAITING, notification)
        }
    }

    private fun startForegroundCompat(notification: Notification): Boolean = try {
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(
                ReplyNotifier.NOTIFICATION_WAITING,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(ReplyNotifier.NOTIFICATION_WAITING, notification)
        }
        true
    } catch (_: Exception) {
        false
    }

    private fun finish() {
        call?.cancel()
        call = null
        runCatching {
            stopForeground(STOP_FOREGROUND_REMOVE)
        }
        stopSelf()
    }

    override fun onDestroy() {
        destroyed = true
        generation++
        call?.cancel()
        executor.shutdownNow()
        super.onDestroy()
    }

    companion object {
        const val ACTION_START = "com.mcgillij.dorf.action.START_MONITOR"
        const val ACTION_STOP = "com.mcgillij.dorf.action.STOP_MONITOR"
        private const val EXTRA_SERVER_URL = "server_url"
        private const val EXTRA_REQUEST_KEY = "request_key"
        private const val EXTRA_PROMPT = "prompt"

        fun start(context: Context, serverUrl: String, requestKey: String, prompt: String) {
            if (serverUrl.isBlank() || requestKey.isBlank()) return
            val intent = Intent(context, ReplyMonitorService::class.java).apply {
                action = ACTION_START
                putExtra(EXTRA_SERVER_URL, serverUrl)
                putExtra(EXTRA_REQUEST_KEY, requestKey)
                putExtra(EXTRA_PROMPT, prompt)
            }
            runCatching { context.startForegroundService(intent) }
        }

        fun stop(context: Context) {
            runCatching {
                context.stopService(Intent(context, ReplyMonitorService::class.java))
            }
        }
    }
}
