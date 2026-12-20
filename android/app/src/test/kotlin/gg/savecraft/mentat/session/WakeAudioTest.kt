package gg.savecraft.mentat.session

import android.app.Application
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.MediaRecorder
import androidx.test.core.app.ApplicationProvider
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
    fun mutedAutoplayDoesNotInterruptListeningButUnmutingDoes() {
        // A client-muted player keeps the music stream active but is absent
        // from Android's public list of active playback configurations.
        playback()
        assertTrue(listener.available())
        assertTrue(listener.available(recording = true))

        playback(AudioAttributes.USAGE_MEDIA)
        assertFalse(listener.available(recording = true))
        assertFalse(listener.available())

        playback()
        assertTrue(listener.available())
    }

    @Test
    fun mutedMediaDoesNotBlockListeningEvenWithAnUnrelatedNotification() {
        playback(AudioAttributes.USAGE_NOTIFICATION)
        assertTrue(listener.available(recording = true))
        playback(AudioAttributes.USAGE_NOTIFICATION, AudioAttributes.USAGE_GAME)
        assertFalse(listener.available(recording = true))
    }

    @Test
    fun streamMuteAndZeroVolumeAllowListeningUntilSoundReturns() {
        playback(AudioAttributes.USAGE_MEDIA)
        shadow.setIsStreamMute(AudioManager.STREAM_MUSIC, true)
        assertTrue(listener.available())
        shadow.setIsStreamMute(AudioManager.STREAM_MUSIC, false)
        audio.setStreamVolume(AudioManager.STREAM_MUSIC, 0, 0)
        assertTrue(listener.available())
        audio.setStreamVolume(AudioManager.STREAM_MUSIC, 4, 0)
        assertFalse(listener.available())
    }

    @Test
    fun mutedPlaybackDoesNotOverrideMicrophoneGuards() {
        playback()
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
