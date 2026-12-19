package gg.savecraft.mentat.session

import kotlin.math.abs
import kotlin.math.log10
import kotlin.math.roundToInt

/** One continuous 16 kHz mono PCM16 stream. Only complete 20 ms frames contribute to the score. */
internal class WakeQuality {
    private val energies = DoubleArray(WINDOW_FRAMES)
    private val clips = IntArray(WINDOW_FRAMES)
    private var next = 0
    private var size = 0

    // Reads can split a frame. Carry only its running totals across reads.
    private var frameSamples = 0
    private var squares = 0.0
    private var clipped = 0

    fun add(samples: ShortArray, count: Int = samples.size) {
        require(count in 0..samples.size)
        for (i in 0 until count) {
            val sample = samples[i].toDouble()
            squares += sample * sample
            if (abs(sample) >= 32_760) clipped++
            frameSamples++
            if (frameSamples == FRAME_SAMPLES) {
                energies[next] = squares / FRAME_SAMPLES
                clips[next] = clipped
                next = (next + 1) % WINDOW_FRAMES
                size = minOf(size + 1, WINDOW_FRAMES)
                frameSamples = 0
                squares = 0.0
                clipped = 0
            }
        }
    }

    fun score(): Int? {
        if (size < MIN_FRAMES) return null
        val sorted = energies.copyOf(size)
        sorted.sort()
        val floor = sorted[(size - 1) * 15 / 100]
        val speech = sorted[(size - 1) * 90 / 100]
        val clarity = (10 * log10((speech + 1) / (floor + 1))).coerceIn(0.0, 35.0)
        val level = (10 * log10((speech + 1) / (32_768.0 * 32_768.0)) + 60).coerceIn(0.0, 50.0)
        val penalty = minOf(30.0, 300.0 * clips.sum() / (FRAME_SAMPLES * size))
        return (2 * clarity + 0.6 * level - penalty).coerceAtLeast(0.0).roundToInt()
    }

    private companion object {
        const val FRAME_SAMPLES = 320
        const val MIN_FRAMES = 15
        const val WINDOW_FRAMES = 75
    }
}
