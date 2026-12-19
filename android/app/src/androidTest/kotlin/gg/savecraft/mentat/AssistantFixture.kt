package gg.savecraft.mentat

import android.os.Build
import androidx.test.platform.app.InstrumentationRegistry
import gg.savecraft.mentat.session.AppSettings
import gg.savecraft.mentat.session.WakeListenerService
import org.junit.Assert.assertEquals
import org.junit.Assume.assumeTrue
import org.junit.Test

/** Only for the disposable, no-audio emulator in scripts/assistant-check.sh. */
class AssistantFixture {
    @Test
    fun configure() {
        val options = InstrumentationRegistry.getArguments()
        assumeTrue(Build.HARDWARE in setOf("ranchu", "goldfish") && options.containsKey("fixtureListening"))
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val settings = AppSettings(context)
        val enabled = options.getString("fixtureListening").toBoolean()
        if (enabled) {
            check(settings.deviceToken == null)
            settings.saveTokenEndpointUrl("https://127.0.0.1:1")
            check(context.getSharedPreferences("mentat-settings", 0).edit().commit())
            settings.saveDeviceToken("0".repeat(64))
            settings.setListeningEnabled(true)
        } else {
            WakeListenerService.stop(context)
        }
        assertEquals(enabled, settings.listeningEnabled)
    }
}
