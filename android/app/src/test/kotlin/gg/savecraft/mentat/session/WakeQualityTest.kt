package gg.savecraft.mentat.session

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class WakeQualityTest {
    private fun frames(count: Int, amplitude: Int) = ShortArray(count * 320) { amplitude.toShort() }

    @Test
    fun quietThenLoudScores89() {
        val quality = WakeQuality()
        quality.add(frames(25, 100))
        quality.add(frames(50, 4_000))
        assertEquals(89, quality.score())
    }

    @Test
    fun averagesSquaredSamplesWithinEachFrame() {
        val quality = WakeQuality()
        quality.add(frames(25, 100))
        // One quarter of each frame at 8,000 has the same energy as a constant 4,000.
        val frame = ShortArray(320) { if (it < 80) 8_000 else 0 }
        repeat(50) { quality.add(frame) }
        assertEquals(89, quality.score())
    }

    @Test
    fun omitsShortInputAndScoresSilenceAtExactlyFifteenFrames() {
        val quality = WakeQuality()
        quality.add(ShortArray(15 * 320 - 1))
        assertNull(quality.score())
        quality.add(shortArrayOf(0))
        assertEquals(0, quality.score())
    }

    @Test
    fun noisyBackgroundReducesClarity() {
        val quality = WakeQuality()
        quality.add(frames(25, 3_000))
        quality.add(frames(50, 4_000))
        assertEquals(30, quality.score())
    }

    @Test
    fun clippedSpeechLosesAtMostThirtyPoints() {
        val quality = WakeQuality()
        quality.add(frames(25, 100))
        quality.add(frames(50, -32_768))
        assertEquals(70, quality.score())
    }

    @Test
    fun countsBothClippingThresholdsAndKeepsFractionalPenalty() {
        val quality = WakeQuality()
        quality.add(frames(3, 100))
        quality.add(frames(11, 4_000))
        quality.add(ShortArray(320) { i ->
            val amplitude = if (i < 44) 32_760 else 32_759
            (if (i % 2 == 0) amplitude else -amplitude).toShort()
        })
        // The loudest frame is above the 90th percentile. Its 44 clips cost 2.75 points.
        assertEquals(86, quality.score())
    }

    @Test
    fun usesOnlyLastSeventyFiveFramesForPercentilesAndClipping() {
        val quality = WakeQuality()
        quality.add(frames(40, 32_767))
        quality.add(frames(8, 12_000))
        quality.add(frames(55, 4_000))
        quality.add(frames(12, 100))
        // Sorted indices 11 and 66 are the last frames at 100 and 4,000 respectively.
        assertEquals(89, quality.score())
    }

    @Test
    fun splitReadsIgnoreStaleBufferTailAndFinalPartialFrame() {
        val quality = WakeQuality()
        val samples = frames(25, 100) + frames(50, 4_000) + ShortArray(319) { Short.MIN_VALUE }
        val buffer = ShortArray(1_280)
        var offset = 0
        while (offset < samples.size) {
            buffer.fill(Short.MIN_VALUE)
            val count = minOf(517, samples.size - offset)
            samples.copyInto(buffer, startIndex = offset, endIndex = offset + count)
            quality.add(buffer, count)
            offset += count
        }
        assertEquals(89, quality.score())
    }
}
