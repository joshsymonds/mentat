package gg.savecraft.mentat.wake

import kotlin.math.abs
import kotlin.math.log10

/** Retain only frame statistics. Fixed 10 ms frames keep the estimate independent of read sizes. */
internal class AcousticQuality {
    private val levels = DoubleArray(HISTORY_FRAMES)
    private val clips = IntArray(HISTORY_FRAMES)
    private var next = 0
    private var size = 0

    private var count = 0
    private var sum = 0L
    private var squares = 0L
    private var clipped = 0

    fun add(samples: ShortArray) {
        for (sample in samples) {
            val value = sample.toInt()
            sum += value
            squares += value * value
            if (abs(value) >= 32_000) clipped++
            count++
            if (count == FRAME_SAMPLES) {
                levels[next] = frameDb()
                clips[next] = clipped
                next = (next + 1) % HISTORY_FRAMES
                size = minOf(size + 1, HISTORY_FRAMES)
                clearFrame()
            }
        }
    }

    fun score(): Float {
        // Estimate voiced level from the louder parts of the last 800 ms, so a
        // trailing pause or a single loud click doesn't decide the winner.
        val frames = minOf(size, VOICE_FRAMES)
        var railHits = 0
        val recent = DoubleArray(frames) { offset ->
            val index = (next - 1 - offset + HISTORY_FRAMES) % HISTORY_FRAMES
            railHits += clips[index]
            levels[index]
        }
        recent.sort()
        val voiceDb = if (frames == 0) frameDb() else recent[frames * 4 / 5]
        val clipFraction = if (frames == 0) {
            clipped.toDouble() / count
        } else {
            railHits.toDouble() / (frames * FRAME_SAMPLES)
        }

        // The quieter fifth of the last two seconds estimates ambient level.
        // Scale -60..-12 dBFS and up to 30 dB of contrast into a ranking score.
        val history = levels.copyOf(size)
        history.sort()
        val noiseDb = if (size == 0) voiceDb else history[size / 5]
        val level = ((voiceDb + 60) / 48).coerceIn(0.0, 1.0)
        val contrast = ((voiceDb - noiseDb) / 30).coerceIn(0.0, 1.0)
        // Keep some level information even on cold start. 5% clipping halves the score.
        return (level * (0.25 + 0.75 * contrast) / (1 + 20 * clipFraction)).toFloat()
    }

    fun reset() {
        size = 0
        next = 0
        levels.fill(0.0)
        clips.fill(0)
        clearFrame()
    }

    private fun frameDb(): Double {
        // Remove DC bias and bound the log at one PCM unit of mean square power.
        val mean = sum.toDouble() / count
        val power = squares.toDouble() / count - mean * mean
        return 10 * log10(power.coerceAtLeast(1.0) / (32768.0 * 32768.0))
    }

    private fun clearFrame() {
        count = 0
        sum = 0
        squares = 0
        clipped = 0
    }

    private companion object {
        const val FRAME_SAMPLES = 160
        const val HISTORY_FRAMES = 200
        const val VOICE_FRAMES = 80
    }
}
