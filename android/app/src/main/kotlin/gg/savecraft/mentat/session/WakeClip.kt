package gg.savecraft.mentat.session

import gg.savecraft.mentat.core.WAKE_HISTORY_SAMPLES
import gg.savecraft.mentat.core.WAKE_TAIL_SAMPLES
import java.nio.ByteBuffer
import java.nio.ByteOrder

/** One uninterrupted run. Freeze the ring at the triggering read, even when partial. */
internal class WakeClip {
    private val samples = ShortArray(WAKE_HISTORY_SAMPLES)
    private var next = 0
    private var size = 0
    private val tail = ShortArray(WAKE_TAIL_SAMPLES)
    private var tailSize = 0
    val remainingTail get() = tail.size - tailSize

    fun add(frame: ShortArray, count: Int) {
        check(tailSize == 0)
        val first = minOf(count, samples.size - next)
        frame.copyInto(samples, next, 0, first)
        if (first < count) frame.copyInto(samples, 0, first, count)
        next = (next + count) % samples.size
        size = minOf(size + count, samples.size)
    }

    fun addTail(frame: ShortArray, count: Int) {
        check(size > 0 && count in 1..remainingTail)
        frame.copyInto(tail, tailSize, 0, count)
        tailSize += count
    }

    fun clear() {
        samples.fill(0)
        next = 0
        size = 0
        tail.fill(0)
        tailSize = 0
    }

    fun takePcm(): ByteArray? {
        try {
            if (size == 0 || remainingTail != 0) return null
            val bytes = ByteArray((size + tailSize) * Short.SIZE_BYTES)
            val output = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
            if (size == samples.size) output.put(samples, next, samples.size - next)
            output.put(samples, 0, next)
            output.put(tail)
            return bytes
        } finally {
            clear()
        }
    }
}
