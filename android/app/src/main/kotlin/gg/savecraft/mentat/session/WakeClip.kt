package gg.savecraft.mentat.session

import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible

/** One uninterrupted detector run. The final read is included, even when partial. */
internal class WakeClip {
    private val samples = ShortArray(3 * 16_000)
    private var next = 0
    private var size = 0

    fun add(frame: ShortArray, count: Int) {
        val first = minOf(count, samples.size - next)
        frame.copyInto(samples, next, 0, first)
        if (first < count) frame.copyInto(samples, 0, first, count)
        next = (next + count) % samples.size
        size = minOf(size + count, samples.size)
    }

    fun clear() {
        samples.fill(0)
        next = 0
        size = 0
    }

    fun takePcm(): ByteArray {
        val bytes = ByteArray(size * Short.SIZE_BYTES)
        val output = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        if (size == samples.size) output.put(samples, next, samples.size - next)
        output.put(samples, 0, next)
        clear()
        return bytes
    }
}

/** One upload across service restarts. A slow socket drops subsequent clips without queuing. */
internal class WakeClipUploads(private val dispatcher: CoroutineDispatcher = Dispatchers.IO) {
    private val busy = AtomicBoolean()

    /** On success the job owns the frozen ring, even if cancelled before dispatch. */
    fun submit(scope: CoroutineScope, clip: WakeClip, upload: (ByteArray) -> Unit): Boolean {
        if (!busy.compareAndSet(false, true)) return false
        try {
            scope.launch(dispatcher) {
                try {
                    val pcm = clip.takePcm()
                    try {
                        if (pcm.isNotEmpty()) runInterruptible { upload(pcm) }
                    } finally {
                        pcm.fill(0)
                    }
                } catch (_: Exception) {
                    // Best effort only. Never log the body, credentials or server errors.
                }
            }.invokeOnCompletion {
                clip.clear()
                busy.set(false)
            }
            return true
        } catch (_: Exception) {
            busy.set(false)
            return false
        }
    }

    companion object {
        val shared = WakeClipUploads()
    }
}
