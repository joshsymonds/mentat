package gg.savecraft.mentat.session

import android.app.Application
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.MediaRecorder
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class WakeAudioTest {
    private val app = ApplicationProvider.getApplicationContext<Application>()
    private val audio = app.getSystemService(AudioManager::class.java)
    private val shadow = shadowOf(audio)
    private val listener = WakeAudio(app)

    private fun playback(vararg usages: Int) {
        shadow.setIsMusicActive(true)
        audio.setStreamVolume(AudioManager.STREAM_MUSIC, 4, 0)
        shadow.setActivePlaybackConfigurationsFor(usages.map { AudioAttributes.Builder().setUsage(it).build() })
    }

    @Test
    fun musicAllowsWakeDetectionAtNormalLowAndMutedVolume() {
        playback(AudioAttributes.USAGE_MEDIA)
        for (volume in listOf(4, 1, 0)) {
            audio.setStreamVolume(AudioManager.STREAM_MUSIC, volume, 0)
            assertTrue(listener.available())
            assertTrue(listener.available(recording = true))
        }
        audio.setStreamVolume(AudioManager.STREAM_MUSIC, 4, 0)
        shadow.setIsStreamMute(AudioManager.STREAM_MUSIC, true)
        assertTrue(listener.available())
    }

    @Test
    fun playbackStartingMidWakeDoesNotDropAudioOrVerificationTail() = runTest {
        val clip = WakeClip()
        var frames = 0
        val confidence = readWakeFrames(
            clip = clip,
            read = { _, limit -> limit },
            process = { _, _ ->
                if (++frames == 1) {
                    playback(AudioAttributes.USAGE_MEDIA)
                    null
                } else 0.8f
            },
            available = { listener.available(recording = true) },
            now = { frames * 260L },
        )
        assertEquals(0.8f, checkNotNull(confidence), 0f)
        assertEquals((2 * 1_280 + 1_600) * 2, checkNotNull(clip.takePcm()).size)
    }

    @Test
    fun mutedAutoplayAndNotificationsAllowListening() {
        playback()
        assertTrue(listener.available())
        playback(AudioAttributes.USAGE_NOTIFICATION)
        assertTrue(listener.available(recording = true))
    }

    @Test
    fun musicDoesNotOverrideMicrophoneGuards() {
        playback(AudioAttributes.USAGE_MEDIA)
        audio.mode = AudioManager.MODE_IN_CALL
        assertFalse(listener.available())
        audio.mode = AudioManager.MODE_NORMAL
        audio.isMicrophoneMute = true
        assertFalse(listener.available())
        audio.isMicrophoneMute = false
        audio.mode = AudioManager.MODE_IN_COMMUNICATION
        assertFalse(listener.available(recording = true))
        audio.mode = AudioManager.MODE_NORMAL
        val other = shadow.createActiveRecordingConfiguration(10, MediaRecorder.AudioSource.MIC, "other.app")
        shadow.setActiveRecordingConfigurations(listOf(other), false)
        assertFalse(listener.available())
        val own = shadow.createActiveRecordingConfiguration(11, MediaRecorder.AudioSource.VOICE_RECOGNITION, app.packageName)
        shadow.setActiveRecordingConfigurations(listOf(own, other), false)
        assertFalse(listener.available(recording = true))
    }
}
