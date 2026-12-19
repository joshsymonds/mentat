package gg.savecraft.mentat.wake

import android.content.Context
import io.homeassistant.companion.android.microwakeword.MicroWakeWord
import java.lang.ref.Reference
import java.nio.ByteBuffer
import java.nio.ByteOrder

/** One continuous stream of mono 16 kHz PCM16. Reset across capture gaps. */
class HeyGoogleDetector internal constructor(private val engine: WakeWordEngine) : AutoCloseable {
    constructor(context: Context) : this(NativeEngine(context))

    private val quality = AcousticQuality()
    private var closed = false

    /** A binary hit returns relative acoustic quality in [0, 1] for arbitration. */
    @Synchronized
    fun process(samples: ShortArray, count: Int): Float? {
        check(!closed) { "Detector is closed" }
        require(count in 0..samples.size) { "Invalid PCM sample count" }
        if (count == 0) return null

        // JNI takes the entire array. AudioRecord can leave stale PCM past count.
        val input = if (count == samples.size) samples else samples.copyOf(count)
        try {
            val detected = engine.process(input)
            quality.add(input)
            return if (detected) quality.score() else null
        } finally {
            if (input !== samples) input.fill(0)
        }
    }

    @Synchronized
    fun reset() {
        check(!closed) { "Detector is closed" }
        quality.reset()
        engine.reset()
    }

    @Synchronized
    override fun close() {
        if (closed) return
        closed = true
        quality.reset()
        engine.close()
    }
}

internal interface WakeWordEngine : AutoCloseable {
    fun process(samples: ShortArray): Boolean
    fun reset()
}

private class NativeEngine(context: Context) : WakeWordEngine {
    private val model = context.assets.open("hey_google.tflite").use { asset ->
        val bytes = asset.readBytes()
        check(bytes.isNotEmpty()) { "Empty hey_google.tflite" }
        ByteBuffer.allocateDirect(bytes.size).order(ByteOrder.nativeOrder()).apply {
            put(bytes)
            flip()
        }
    }
    private val handle = MicroWakeWord.nativeCreate(
        modelBuffer = model,
        sampleRate = 16_000,
        featureStepSizeMs = 10,
        probabilityCutoff = 0.99f,
        slidingWindowSize = 5,
    ).also { check(it != 0L) { "Could not initialize microWakeWord" } }

    override fun process(samples: ShortArray): Boolean = withModel {
        MicroWakeWord.nativeProcessAudio(handle, samples)
    }

    override fun reset() = withModel { MicroWakeWord.nativeReset(handle) }

    override fun close() = withModel { MicroWakeWord.nativeDestroy(handle) }

    // JNI only receives a handle after creation. Keep the borrowed model memory
    // reachable through the return of every native call, including destruction.
    private inline fun <T> withModel(call: () -> T): T {
        try {
            return call()
        } finally {
            Reference.reachabilityFence(model)
        }
    }
}
