package gg.savecraft.mentat.wake

import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.assertNull
import org.junit.Test

class HeyGoogleDetectorSmokeTest {
    @Test
    fun bundledModelIgnoresSilenceBeforeAndAfterReset() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val silence = ShortArray(320)
        HeyGoogleDetector(context).use { detector ->
            repeat(100) { assertNull(detector.process(silence, silence.size)) }
            detector.reset()
            repeat(100) { assertNull(detector.process(silence, silence.size)) }
        }
    }
}
