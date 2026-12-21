package gg.savecraft.mentat.session

import android.app.AlarmManager
import android.app.Application
import android.media.AudioManager
import android.os.SystemClock
import android.provider.Settings
import androidx.test.core.app.ApplicationProvider
import gg.savecraft.mentat.core.PhoneCommand
import java.io.File
import java.time.Duration
import java.time.Instant
import javax.xml.parsers.DocumentBuilderFactory
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowAlarmManager
import org.robolectric.shadows.ShadowSystemClock

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class TimerReceiverTest {
    @Test fun exactPermissionAndPrivateReceiverAreDeclared() {
        val manifest = DocumentBuilderFactory.newInstance().newDocumentBuilder()
            .parse(File("src/main/AndroidManifest.xml"))
        val permissions = manifest.getElementsByTagName("uses-permission")
        assertTrue((0 until permissions.length).any {
            permissions.item(it).attributes.getNamedItem("android:name").nodeValue ==
                "android.permission.SCHEDULE_EXACT_ALARM"
        })
        val receivers = manifest.getElementsByTagName("receiver")
        val receiver = (0 until receivers.length).map { receivers.item(it) }.single {
            it.attributes.getNamedItem("android:name").nodeValue == ".session.TimerReceiver"
        }
        assertEquals("false", receiver.attributes.getNamedItem("android:exported").nodeValue)
    }

    @Test fun schedulesPrivateWakeupAndSoundsOnlyOnceForCurrentRevision() {
        val app = ApplicationProvider.getApplicationContext<Application>()
        Settings.Global.putInt(app.contentResolver, Settings.Global.BOOT_COUNT, 1)
        val manager = shadowOf(app.getSystemService(AlarmManager::class.java))
        val audio = app.getSystemService(AudioManager::class.java)
        val timers = localTimers(app)
        val deadline = Instant.now().plusSeconds(120)
        val start = PhoneCommand.ManageTimer("a", deadline, "start", label = "Tea", seconds = 20)
        fun checkFailure(error: String) {
            val result = timers.execute(start).toJson()
            assertEquals("a", result.getString("id"))
            assertEquals("error", result.getString("status"))
            assertFalse(result.has("payload"))
            val detail = JSONObject(result.getString("detail"))
            assertEquals("start", detail.getString("operation"))
            assertEquals(error, detail.getString("error"))
            assertEquals(0, detail.getJSONArray("timers").length())
            assertTrue(manager.scheduledAlarms.isEmpty())
            assertNull(shadowOf(app).nextStartedActivity)
        }
        ShadowAlarmManager.setCanScheduleExactAlarms(false)
        checkFailure("exact alarm permission required")
        ShadowAlarmManager.setCanScheduleExactAlarms(true)
        audio.setStreamVolume(AudioManager.STREAM_ALARM, 0, 0)
        checkFailure("alarm volume is muted")
        assertEquals(0, audio.getStreamVolume(AudioManager.STREAM_ALARM))
        audio.setStreamVolume(AudioManager.STREAM_ALARM, 4, 0)
        val expected = SystemClock.elapsedRealtime() + 20000
        val result = timers.execute(start)
        assertEquals(result.detail, "ok", result.status)
        val alarm = manager.scheduledAlarms.single()
        assertEquals(AlarmManager.ELAPSED_REALTIME_WAKEUP, alarm.type)
        assertEquals(expected, alarm.triggerAtMs)
        assertTrue(alarm.isAllowWhileIdle)
        val pending = requireNotNull(alarm.operation)
        assertTrue(pending.isImmutable)
        val old = shadowOf(pending).savedIntent
        assertEquals(TimerReceiver::class.java.name, old.component?.className)
        assertNull(old.data)
        assertEquals("ok", timers.execute(start.copy(id = "b", operation = "update", seconds = 30)).status)
        val current = shadowOf(requireNotNull(manager.scheduledAlarms.single().operation)).savedIntent
        var rings = 0
        val receiver = TimerReceiver()
        ShadowSystemClock.advanceBy(Duration.ofSeconds(31))
        receiver.deliver(app, old) { rings++ }
        receiver.deliver(app, current) { rings++ }
        receiver.deliver(app, current) { rings++ }
        assertEquals(1, rings)
    }
}
