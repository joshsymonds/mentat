package gg.savecraft.mentat

import android.app.Application
import android.media.AudioManager
import android.os.Looper
import android.provider.Settings
import android.view.ViewGroup
import androidx.compose.ui.node.RootForTest
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.core.view.descendants
import androidx.test.core.app.ApplicationProvider
import gg.savecraft.mentat.session.AppSettings
import java.time.Duration
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowAlarmManager

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class DeviceSetupActivityTest {
    // Read the merged Compose tree so the test clicks the actual settings button.
    private fun DeviceSetupActivity.findText(text: String): SemanticsNode? {
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofMillis(100))
        val root = (window.decorView as ViewGroup).descendants.filterIsInstance<RootForTest>().single()
        fun find(node: SemanticsNode): SemanticsNode? {
            if (node.config.getOrNull(SemanticsProperties.Text)?.any { it.text.contains(text) } == true) return node
            return node.children.firstNotNullOfOrNull(::find)
        }
        return find(root.semanticsOwner.rootSemanticsNode)
    }

    @Test fun timersRequireAnExplicitTapAndReflectTheUsersChoiceOnResume() {
        val app = ApplicationProvider.getApplicationContext<Application>()
        AppSettings(app).saveDeviceToken("a".repeat(64))
        ShadowAlarmManager.setCanScheduleExactAlarms(false)
        val audio = app.getSystemService(AudioManager::class.java)
        audio.setStreamVolume(AudioManager.STREAM_ALARM, 0, 0)
        val controller = Robolectric.buildActivity(DeviceSetupActivity::class.java).setup()
        val activity = controller.get()
        val shadow = shadowOf(activity)

        assertNotNull(activity.findText("This phone"))
        val button = requireNotNull(activity.findText("Open Alarms & reminders"))
        assertNotNull(activity.findText("Alarm volume is muted"))
        assertEquals(0, audio.getStreamVolume(AudioManager.STREAM_ALARM))
        assertNull(shadow.nextStartedActivity)
        button.config[SemanticsActions.OnClick].action!!.invoke()
        val intent = shadow.nextStartedActivity
        assertEquals(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM, intent?.action)
        assertEquals("package:${app.packageName}", intent?.dataString)

        controller.pause().resume()
        assertNotNull(activity.findText("Open Alarms & reminders"))
        assertNull(shadow.nextStartedActivity)

        controller.pause()
        ShadowAlarmManager.setCanScheduleExactAlarms(true)
        audio.setStreamVolume(AudioManager.STREAM_ALARM, 4, 0)
        controller.resume()
        assertNotNull(activity.findText("Alarms & reminders access is on"))
        assertNull(activity.findText("Open Alarms & reminders"))
        assertNull(activity.findText("Alarm volume is muted"))
        assertNull(shadow.nextStartedActivity)

        controller.pause()
        ShadowAlarmManager.setCanScheduleExactAlarms(false)
        controller.resume()
        val revoked = requireNotNull(activity.findText("Open Alarms & reminders"))
        assertNull(shadow.nextStartedActivity)
        shadowOf(app).checkActivities(true)
        revoked.config[SemanticsActions.OnClick].action!!.invoke()
        assertNotNull(activity.findText("Special app access"))
        controller.pause().stop().destroy()
    }
}
