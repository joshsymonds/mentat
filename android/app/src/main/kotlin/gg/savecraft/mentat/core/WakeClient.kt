package gg.savecraft.mentat.core

import android.util.JsonReader
import android.util.JsonToken
import java.net.HttpURLConnection
import org.json.JSONObject

class WakeClient internal constructor(private val http: MentatHttp) {
    constructor(baseUrl: String, deviceToken: String) : this(MentatHttp(baseUrl, deviceToken))

    /** Blocking. Only an explicit win for this claim may start voice. */
    fun claim(
        id: String,
        confidence: Float,
        active: Boolean,
        headset: Boolean,
        quality: Int? = null,
    ): Boolean {
        if (!http.registered || !WAKE_ID.matches(id) || confidence !in 0f..1f) return false
        if (quality != null && quality !in 0..100) return false
        return try {
            val body = JSONObject()
                .put("id", id)
                .put("confidence", confidence.toDouble())
                .put("active", active)
                .put("headset", headset)
                .putOpt("quality", quality)
                .toString().toByteArray(Charsets.UTF_8)
            val connection = http.open("/v1/wake/claim", TIMEOUT_MILLIS, TIMEOUT_MILLIS)
            try {
                connection.postJson(body)
                if (connection.responseCode != HttpURLConnection.HTTP_OK) return false
                val bytes = connection.inputStream.use { it.readNBytes(MAX_RESPONSE_BYTES + 1) }
                bytes.size <= MAX_RESPONSE_BYTES && won(bytes, id)
            } finally {
                connection.disconnect()
            }
        } catch (_: Exception) {
            false
        }
    }

    private fun won(bytes: ByteArray, id: String): Boolean =
        JsonReader(bytes.inputStream().reader(Charsets.UTF_8)).use { json ->
            var responseId: String? = null
            var won: Boolean? = null
            json.beginObject()
            while (json.hasNext()) {
                when (json.nextName()) {
                    "id" -> {
                        if (responseId != null || json.peek() != JsonToken.STRING) return@use false
                        responseId = json.nextString()
                    }
                    "won" -> {
                        if (won != null || json.peek() != JsonToken.BOOLEAN) return@use false
                        won = json.nextBoolean()
                    }
                    else -> return@use false
                }
            }
            json.endObject()
            responseId == id && won == true && json.peek() == JsonToken.END_DOCUMENT
        }

    private companion object {
        const val TIMEOUT_MILLIS = 3_000
        const val MAX_RESPONSE_BYTES = 1_024
    }
}
