package gg.savecraft.mentat.wake

import kotlin.math.PI
import kotlin.math.sin
import kotlin.random.Random
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class HeyGoogleDetectorTest {
    @Test
    fun onlyTheEngineCanTriggerAndZeroQualityStillMeansAHit() {
        val engine = FakeEngine()
        HeyGoogleDetector(engine).use { detector ->
            val tone = phrase()
            assertNull(detector.process(tone, tone.size))
            detector.reset()
            engine.hit = true
            assertEquals(0f, detector.process(ShortArray(320), 320))
            engine.hit = false
            assertNull(detector.process(ShortArray(320), 320))
        }
    }

    @Test
    fun shortReadExcludesStaleTailFromInferenceAndQualityAndPreservesCallerBuffer() {
        val valid = phrase()
        val buffer = valid + ShortArray(16_000) { if (it % 2 == 0) Short.MIN_VALUE else Short.MAX_VALUE }
        val original = buffer.copyOf()
        val engine = FakeEngine { assertArrayEquals(valid, it) }
        engine.hit = true
        HeyGoogleDetector(engine).use { detector ->
            assertEquals(score(valid), detector.process(buffer, valid.size))
        }
        assertArrayEquals(original, buffer)
    }

    @Test
    fun emptyAndInvalidReadsNeverReachTheEngine() {
        val engine = FakeEngine()
        engine.hit = true
        HeyGoogleDetector(engine).use { detector ->
            val samples = ShortArray(320)
            assertNull(detector.process(samples, 0))
            assertThrows(IllegalArgumentException::class.java) { detector.process(samples, -1) }
            assertThrows(IllegalArgumentException::class.java) { detector.process(samples, 321) }
            assertEquals(0, engine.calls)
        }
    }

    @Test
    fun cleanVoiceOutranksFaintNoisyAndClippedCopiesEvenWithAQuietTail() {
        val clean = score(phrase())
        val faint = score(phrase(amplitude = 400))
        val noisy = score(phrase(noise = 5_000))
        val clipped = score(phrase(amplitude = 80_000))

        assertTrue(clean > 0.7f)
        assertTrue(faint in 0f..(clean - 0.2f))
        assertTrue(noisy in 0f..(clean - 0.2f))
        assertTrue(clipped in 0f..(clean - 0.2f))
    }

    @Test
    fun steadyNoiseDcAndASingleSpikeDoNotLookLikeClearSpeech() {
        assertTrue(score(phrase(amplitude = 0, noise = 6_000)) < 0.3f)
        assertEquals(0f, score(ShortArray(16_000) { Short.MIN_VALUE }), 0f)
        val spike = ShortArray(16_000)
        spike[15_999] = Short.MAX_VALUE
        assertEquals(0f, score(spike), 0f)
    }

    @Test
    fun coldStartHandlesLessThanAFrameAndBothPcmExtremes() {
        assertEquals(0f, score(shortArrayOf(0)), 0f)
        val rails = shortArrayOf(Short.MIN_VALUE, Short.MAX_VALUE)
        assertTrue(score(rails) < score(shortArrayOf(-5_000, 5_000)))
    }

    @Test
    fun irregularReadsGiveTheSameScoreAndOldClippingAgesOut() {
        val samples = phrase()
        val stale = ShortArray(8_000) { if (it % 2 == 0) Short.MIN_VALUE else Short.MAX_VALUE }
        val engine = FakeEngine()
        HeyGoogleDetector(engine).use { detector ->
            assertNull(detector.process(stale, stale.size))
            var start = 0
            while (start < samples.size) {
                val end = minOf(start + 257, samples.size)
                engine.hit = end == samples.size
                val result = detector.process(samples.copyOfRange(start, end), end - start)
                if (engine.hit) assertEquals(score(samples), result) else assertNull(result)
                start = end
            }
        }
    }

    @Test
    fun resetClearsBothEngineAndQualityIncludingAnUnfinishedFrame() {
        val engine = FakeEngine()
        HeyGoogleDetector(engine).use { detector ->
            val old = phrase() + ShortArray(159) { Short.MAX_VALUE }
            assertNull(detector.process(old, old.size))
            detector.reset()
            assertEquals(1, engine.resets)
            engine.hit = true
            val fresh = ShortArray(160) { if (it % 2 == 0) -1_000 else 1_000 }
            assertEquals(score(fresh), detector.process(fresh, fresh.size))
        }
    }

    @Test
    fun closeDestroysOnceAndPreventsCallsThroughADeadHandle() {
        val engine = FakeEngine()
        val detector = HeyGoogleDetector(engine)
        detector.close()
        detector.close()
        assertEquals(1, engine.closes)
        assertThrows(IllegalStateException::class.java) { detector.reset() }
        assertThrows(IllegalStateException::class.java) { detector.process(ShortArray(160), 160) }
        assertEquals(0, engine.resets)
        assertEquals(0, engine.calls)
    }

    // Two seconds of seeded background with a 400 ms, 200 Hz tone ending 100 ms before the hit.
    private fun phrase(amplitude: Int = 6_000, noise: Int = 50): ShortArray {
        val random = Random(42)
        return ShortArray(32_000) { index ->
            val tone = if (index in 24_000 until 30_400) amplitude * sin(2 * PI * index / 80) else 0.0
            val sample = tone.toInt() + random.nextInt(-noise, noise + 1)
            sample.coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort()
        }
    }

    private fun score(samples: ShortArray): Float {
        val engine = FakeEngine()
        engine.hit = true
        return HeyGoogleDetector(engine).use { detector ->
            checkNotNull(detector.process(samples, samples.size)).also { assertTrue(it in 0f..1f) }
        }
    }

    private class FakeEngine(private val inspect: (ShortArray) -> Unit = {}) : WakeWordEngine {
        var hit = false
        var calls = 0
        var resets = 0
        var closes = 0

        override fun process(samples: ShortArray): Boolean {
            calls++
            inspect(samples)
            return hit
        }

        override fun reset() {
            resets++
        }

        override fun close() {
            closes++
        }
    }
}
