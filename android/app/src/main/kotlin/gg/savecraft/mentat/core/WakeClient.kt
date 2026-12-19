package gg.savecraft.mentat.core

import android.util.JsonReader
import android.util.JsonToken
import java.net.HttpURLConnection
import org.json.JSONObject

/** The optional one-shot POST is bound to the enrollment and ID that received the offer. */
internal class WakeVerdict(
    val id: String,
    val won: Boolean,
    val uploadClip: ((ByteArray) -> Unit)? = null,
)

class WakeClient internal constructor(private val http: MentatHttp) {
    constructor(baseUrl: String, deviceToken: String) : this(MentatHttp(baseUrl, deviceToken))

    /** Blocking. A malformed response is distinct from an explicit loss. */
    internal fun claim(
        id: String,
        confidence: Float,
        active: Boolean,
        headset: Boolean,
        quality: Int? = null,
    ): WakeVerdict? {
        if (!http.registered || !WAKE_ID.matches(id) || confidence !in 0f..1f) return null
        if (quality != null && quality !in 0..100) return null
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
                if (connection.responseCode != HttpURLConnection.HTTP_OK) return null
                val bytes = connection.inputStream.use { it.readNBytes(MAX_RESPONSE_BYTES + 1) }
                if (bytes.size > MAX_RESPONSE_BYTES) return null
                val won = won(bytes, id) ?: return null
                if (offersClip(connection, id)) {
                    WakeVerdict(id, won) { pcm -> postClip(id, pcm) }
                } else {
                    WakeVerdict(id, won)
                }
            } finally {
                connection.disconnect()
            }
        } catch (_: Exception) {
            null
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

    private fun offersClip(connection: HttpURLConnection, id: String): Boolean = try {
        // Header names are case insensitive. Reject duplicate or combined offers.
        connection.headerFields.entries
            .filter { it.key.equals("X-Mentat-Wake-Clip", ignoreCase = true) }
            .flatMap { it.value }.singleOrNull() == id
    } catch (_: Exception) {
        false // A header lookup failure must not change the verdict.
    }

    private fun postClip(id: String, pcm: ByteArray) {
        require(pcm.size in 2..96_000 && pcm.size % 2 == 0)
        val connection = http.open("/v1/wake/clip", CLIP_TIMEOUT_MILLIS, CLIP_TIMEOUT_MILLIS)
        try {
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("X-Mentat-Wake", id)
            connection.setRequestProperty("Content-Type", "application/octet-stream")
            connection.setFixedLengthStreamingMode(pcm.size)
            connection.outputStream.use {
                if (Thread.currentThread().isInterrupted) return
                it.write(pcm)
                pcm.fill(0) // Release audio before waiting for the response.
            }
            check(connection.responseCode == HttpURLConnection.HTTP_NO_CONTENT)
        } finally {
            connection.disconnect()
        }
    }

    private companion object {
        const val TIMEOUT_MILLIS = 3_000
        const val MAX_RESPONSE_BYTES = 1_024
        const val CLIP_TIMEOUT_MILLIS = 2_000
    }
}
