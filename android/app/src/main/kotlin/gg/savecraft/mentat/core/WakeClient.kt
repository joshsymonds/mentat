package gg.savecraft.mentat.core

import android.util.JsonReader
import android.util.JsonToken
import java.net.HttpURLConnection
import java.util.Base64
import org.json.JSONObject

internal const val WAKE_HISTORY_SAMPLES = 3 * 16_000
internal const val WAKE_TAIL_SAMPLES = 1_600

internal class WakeVerdict(val id: String, val won: Boolean)

class WakeClient internal constructor(private val http: MentatHttp) {
    constructor(baseUrl: String, deviceToken: String) : this(MentatHttp(baseUrl, deviceToken))

    /** Blocking. Consumes and wipes pcm. Only an explicit matching verdict counts. */
    internal fun verify(
        id: String,
        confidence: Float,
        active: Boolean,
        headset: Boolean,
        pcm: ByteArray,
        quality: Int? = null,
        canSend: () -> Boolean = { true },
    ): WakeVerdict? {
        try {
            if (!http.registered || !WAKE_ID.matches(id) || confidence !in 0f..1f) return null
            if (quality != null && quality !in 0..100) return null
            val historyBytes = pcm.size - WAKE_TAIL_SAMPLES * Short.SIZE_BYTES
            if (historyBytes !in 2..(WAKE_HISTORY_SAMPLES * Short.SIZE_BYTES) || historyBytes % 2 != 0) return null
            if (!canSend()) return null
            val metadata = JSONObject()
                .put("id", id)
                .put("confidence", confidence.toDouble())
                .put("active", active)
                .put("headset", headset)
                .putOpt("quality", quality)
            val connection = http.open("/v1/wake/verify", TIMEOUT_MILLIS, TIMEOUT_MILLIS)
            try {
                if (!connection.sendVerification(metadata, pcm, canSend)) return null
                if (connection.responseCode != HttpURLConnection.HTTP_OK) return null
                val bytes = connection.inputStream.use { it.readNBytes(MAX_RESPONSE_BYTES + 1) }
                if (bytes.size > MAX_RESPONSE_BYTES) return null
                return WakeVerdict(id, won(bytes, id) ?: return null)
            } finally {
                connection.disconnect()
            }
        } catch (_: Exception) {
            return null
        } finally {
            pcm.fill(0)
        }
    }

    private fun HttpURLConnection.sendVerification(
        metadata: JSONObject,
        pcm: ByteArray,
        canSend: () -> Boolean,
    ): Boolean {
        // Keep audio out of immutable strings. Standard base64 needs no JSON escaping.
        val prefix = (metadata.toString().dropLast(1) + ",\"pcm16le\":\"").toByteArray()
        val suffix = "\"}".toByteArray()
        val encoded = Base64.getEncoder().encode(pcm)
        pcm.fill(0)
        try {
            requestMethod = "POST"
            doOutput = true
            setRequestProperty("Content-Type", "application/json")
            setFixedLengthStreamingMode(prefix.size + encoded.size + suffix.size)
            outputStream.use {
                // Connecting can outlive cancellation or a change of enrollment.
                if (!canSend()) return false
                it.write(prefix)
                it.write(encoded)
                it.write(suffix)
            }
            return true
        } finally {
            encoded.fill(0)
        }
    }

    private fun won(bytes: ByteArray, id: String): Boolean? =
        JsonReader(bytes.inputStream().reader(Charsets.UTF_8)).use { json ->
            var responseId: String? = null
            var won: Boolean? = null
            json.beginObject()
            while (json.hasNext()) {
                when (json.nextName()) {
                    "id" -> {
                        if (responseId != null || json.peek() != JsonToken.STRING) return@use null
                        responseId = json.nextString()
                    }
                    "won" -> {
                        if (won != null || json.peek() != JsonToken.BOOLEAN) return@use null
                        won = json.nextBoolean()
                    }
                    else -> return@use null
                }
            }
            json.endObject()
            if (responseId == id && json.peek() == JsonToken.END_DOCUMENT) won else null
        }

    private companion object {
        const val TIMEOUT_MILLIS = 3_000
        const val MAX_RESPONSE_BYTES = 1_024
    }
}
