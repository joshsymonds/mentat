package io.homeassistant.companion.android.microwakeword

import java.nio.ByteBuffer

// The bundled Home Assistant library binds these static methods by JVM name.
internal class MicroWakeWord private constructor() {
    companion object {
        init {
            System.loadLibrary("microwakeword")
        }

        @JvmStatic
        external fun nativeCreate(
            modelBuffer: ByteBuffer,
            sampleRate: Int,
            featureStepSizeMs: Int,
            probabilityCutoff: Float,
            slidingWindowSize: Int,
        ): Long

        @JvmStatic
        external fun nativeProcessAudio(handle: Long, samples: ShortArray): Boolean

        @JvmStatic
        external fun nativeReset(handle: Long)

        @JvmStatic
        external fun nativeDestroy(handle: Long)
    }
}
