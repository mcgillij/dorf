package com.mcgillij.dorf

import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.media.MediaPlayer
import android.os.Looper
import java.io.File
import java.util.concurrent.TimeUnit
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowAudioManager
import org.robolectric.shadows.ShadowMediaPlayer

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class PetAudioTest {
    private val context: Context get() = RuntimeEnvironment.getApplication()

    @Before
    fun configureMedia() {
        ShadowMediaPlayer.resetStaticState()
        ShadowAudioManager.reset()
        ShadowMediaPlayer.setMediaInfoProvider {
            ShadowMediaPlayer.MediaInfo(10_000, 0)
        }
    }

    @After
    fun clearMedia() {
        ShadowMediaPlayer.setCreateListener(null)
        ShadowMediaPlayer.resetStaticState()
        ShadowAudioManager.reset()
    }

    @Test
    fun `play requests focus prepares and stops on completion`() {
        val file = File(context.cacheDir, "reply.wav").apply { writeText("wav") }
        shadowOf(context.getSystemService(AudioManager::class.java))
            .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        var changes = 0
        var errors = 0
        var shadow: ShadowMediaPlayer? = null
        ShadowMediaPlayer.setCreateListener { _, created -> shadow = created }
        val audio = PetAudio(context, { changes++ }, { errors++ })

        audio.play(file)
        shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
        assertTrue(audio.active)
        val created = requireNotNull(shadow)
        assertTrue(created.isPrepared)
        assertTrue(created.isReallyPlaying)
        assertEquals(ShadowMediaPlayer.State.STARTED, created.state)
        assertTrue(changes >= 1)
        assertEquals(0, errors)

        created.invokeCompletionListener()
        assertFalse(audio.active)
        assertEquals(ShadowMediaPlayer.State.END, created.state)
        val manager = shadowOf(context.getSystemService(AudioManager::class.java))
        assertTrue(manager.lastAbandonedAudioFocusRequest != null)
        assertTrue(file.exists())
    }

    @Test
    fun `stop releases playback and abandons audio focus`() {
        val file = File(context.cacheDir, "stop.wav").apply { writeText("wav") }
        shadowOf(context.getSystemService(AudioManager::class.java))
            .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        var changes = 0
        var shadow: ShadowMediaPlayer? = null
        ShadowMediaPlayer.setCreateListener { _, created -> shadow = created }
        val audio = PetAudio(context, { changes++ }, {})

        audio.play(file)
        shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
        val created = requireNotNull(shadow)
        assertTrue(created.isReallyPlaying)
        val before = changes
        audio.stop()
        assertFalse(audio.active)
        assertTrue(changes > before)
        val manager = shadowOf(context.getSystemService(AudioManager::class.java))
        assertTrue(manager.lastAbandonedAudioFocusRequest != null)
        assertTrue(file.exists())
    }

    @Test
    fun `denied audio focus reports an error without opening the file`() {
        val file = File(context.cacheDir, "denied.wav").apply { writeText("wav") }
        val manager = shadowOf(context.getSystemService(AudioManager::class.java))
        manager.setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_FAILED)
        var changes = 0
        var errors = 0
        val audio = PetAudio(context, { changes++ }, { errors++ })

        audio.play(file)
        assertFalse(audio.active)
        assertEquals(1, errors)
        assertEquals(1, changes)
        assertTrue(file.exists())
        assertNull(manager.lastAbandonedAudioFocusRequest)
    }

    @Test
    fun `invalid audio source reports an error and deletes the bad file`() {
        val file = File(context.cacheDir, "broken.wav").apply { writeText("not wav") }
        shadowOf(context.getSystemService(AudioManager::class.java))
            .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        var errors = 0
        val audio = PetAudio(context, {}, { errors++ })
        ShadowMediaPlayer.setMediaInfoProvider {
            throw IllegalArgumentException("bad media")
        }

        audio.play(file)
        assertFalse(audio.active)
        assertEquals(1, errors)
        assertFalse(file.exists())
    }

    @Test
    fun `media errors stop playback delete the file and report once`() {
        val file = File(context.cacheDir, "malformed.wav").apply { writeText("wav") }
        shadowOf(context.getSystemService(AudioManager::class.java))
            .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        var errors = 0
        var shadow: ShadowMediaPlayer? = null
        ShadowMediaPlayer.setCreateListener { _, created -> shadow = created }
        val audio = PetAudio(context, {}, { errors++ })

        audio.play(file)
        shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
        val created = requireNotNull(shadow)
        assertTrue(audio.active)
        created.invokeErrorListener(MediaPlayer.MEDIA_ERROR_UNKNOWN, MediaPlayer.MEDIA_ERROR_MALFORMED)
        assertFalse(audio.active)
        assertEquals(1, errors)
        assertFalse(file.exists())
    }
    @Test
    fun `playback supports pause resume seek speed and becoming noisy`() {
        val file = File(context.cacheDir, "controls.wav").apply { writeText("wav") }
        shadowOf(context.getSystemService(AudioManager::class.java))
            .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        var changes = 0
        var errors = 0
        var shadow: ShadowMediaPlayer? = null
        ShadowMediaPlayer.setCreateListener { _, created -> shadow = created }
        val audio = PetAudio(context, { changes++ }, { errors++ })

        audio.play(file)
        shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
        val created = requireNotNull(shadow)
        assertTrue(audio.isPlaying)
        assertTrue(audio.durationMs > 0)

        audio.pause()
        assertTrue(audio.isPaused)
        assertEquals(ShadowMediaPlayer.State.PAUSED, created.state)
        audio.resume()
        assertFalse(audio.isPaused)
        assertTrue(audio.isPlaying)
        assertEquals(ShadowMediaPlayer.State.STARTED, created.state)

        audio.setSpeed(1.5f)
        assertEquals(1.5f, audio.speed, 0.001f)
        audio.seekTo(4_000)
        shadowOf(Looper.getMainLooper()).idle()
        assertTrue(audio.positionMs >= 0)

        context.sendBroadcast(Intent(AudioManager.ACTION_AUDIO_BECOMING_NOISY))
        shadowOf(Looper.getMainLooper()).idle()
        assertTrue(audio.isPaused)
        assertEquals(0, errors)
        assertTrue(changes >= 4)
        audio.stop()
        assertFalse(audio.active)
    }

    @Test
    fun `playback posts a media style notification with session controls`() {
        val file = File(context.cacheDir, "media.wav").apply { writeText("wav") }
        shadowOf(context.getSystemService(AudioManager::class.java))
            .setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        var shadow: ShadowMediaPlayer? = null
        ShadowMediaPlayer.setCreateListener { _, created -> shadow = created }
        val audio = PetAudio(context, {}, {})
        audio.setTitle("My question")
        assertFalse(PlaybackEngines.useMedia3Runtime())
        audio.play(file)
        shadowOf(Looper.getMainLooper()).idleFor(10, TimeUnit.MILLISECONDS)
        assertTrue(requireNotNull(shadow).isReallyPlaying)
        val manager = context.getSystemService(android.app.NotificationManager::class.java)
        assertTrue(shadowOf(manager).notificationChannels.any { it.id == ReplyNotifier.CHANNEL_PLAYBACK })
        val notification = shadowOf(manager).activeNotifications.firstOrNull {
            it.id == ReplyNotifier.NOTIFICATION_PLAYBACK
        }?.notification
        assertTrue(notification != null)
        assertEquals(android.app.Notification.CATEGORY_TRANSPORT, notification!!.category)
        assertEquals("My question", notification.extras.getString(android.app.Notification.EXTRA_TITLE))
        assertTrue(notification.actions.any { it.title.toString() == context.getString(R.string.playback_pause) })
        assertTrue(notification.actions.any { it.title.toString() == context.getString(R.string.stop) })
        assertTrue(PlaybackActions.handler != null)
        PlaybackActions.handler?.invoke(PlaybackActions.ACTION_TOGGLE)
        shadowOf(Looper.getMainLooper()).idle()
        assertTrue(audio.isPaused)
        PlaybackActions.handler?.invoke(PlaybackActions.ACTION_TOGGLE)
        shadowOf(Looper.getMainLooper()).idle()
        assertFalse(audio.isPaused)
        PlaybackActions.handler?.invoke(PlaybackActions.ACTION_STOP)
        shadowOf(Looper.getMainLooper()).idle()
        assertFalse(audio.active)
        assertTrue(shadowOf(manager).activeNotifications.none { it.id == ReplyNotifier.NOTIFICATION_PLAYBACK })
        assertNull(PlaybackActions.handler)
    }

}
