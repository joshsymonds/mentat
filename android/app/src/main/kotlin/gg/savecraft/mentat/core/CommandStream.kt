package gg.savecraft.mentat.core

import java.io.IOException
import java.net.HttpURLConnection
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal fun defaultBackoffMillis(attempt: Int): Long =
    (1_000L shl attempt.coerceAtMost(6)).coerceAtMost(60_000L)

interface CommandStream {
    suspend fun run(handler: suspend (PhoneCommand) -> PhoneResult)
    fun close()
}

class HttpCommandStream internal constructor(
    private val http: MentatHttp,
    private val connectTimeoutMillis: Int,
    private val readTimeoutMillis: Int,
    private val backoffMillis: (attempt: Int) -> Long,
) : CommandStream {
    constructor(
        baseUrl: String,
        connectTimeoutMillis: Int = DEFAULT_CONNECT_TIMEOUT_MILLIS,
        readTimeoutMillis: Int = DEFAULT_READ_TIMEOUT_MILLIS,
        backoffMillis: (attempt: Int) -> Long = ::defaultBackoffMillis,
        deviceToken: String? = null,
    ) : this(MentatHttp(baseUrl, deviceToken), connectTimeoutMillis, readTimeoutMillis, backoffMillis)

    init {
        http.validate()
    }

    @Volatile
    private var closed = false
    @Volatile
    private var activeConnection: HttpURLConnection? = null

    override suspend fun run(handler: suspend (PhoneCommand) -> PhoneResult) = withContext(Dispatchers.IO) {
        var attempt = 0
        while (isActive && !closed) {
            try {
                readConnection(handler)
                attempt = 0
                throw IOException("Command stream closed")
            } catch (exception: CancellationException) {
                throw exception
            } catch (_: Exception) {
                if (!isActive || closed) {
                    break
                }
                delay(backoffMillis(attempt))
                attempt++
            }
        }
    }

    private suspend fun readConnection(handler: suspend (PhoneCommand) -> PhoneResult) {
        val connection = http.open("/v1/phone/commands", connectTimeoutMillis, readTimeoutMillis)
        activeConnection = connection
        try {
            if (closed) return
            connection.requestMethod = "GET"
            connection.setRequestProperty("Accept", "application/x-ndjson")
            connection.setRequestProperty("X-Mentat-Phone", "1")
            if (connection.responseCode != HttpURLConnection.HTTP_OK) {
                throw IOException("Command endpoint returned HTTP ${connection.responseCode}")
            }
            connection.inputStream.bufferedReader().useLines { lines ->
                lines.forEach { line ->
                    currentCoroutineContext().ensureActive()
                    if (closed) return
                    val json = runCatching { JSONObject(line) }.getOrNull() ?: return@forEach
                    val command = runCatching { PhoneCommand.parse(json) }.getOrNull()
                    val result = when {
                        command == PhoneCommand.Ping -> return@forEach
                        command != null -> handler(command)
                        json.opt("kind") == "manage_timer" -> {
                            val id = json.opt("id") as? String ?: return@forEach
                            if (id.isBlank() || id.length > 128) return@forEach
                            PhoneResult(id, "error", """{"error":"invalid timer request","timers":[]}""")
                        }
                        else -> return@forEach
                    }
                    currentCoroutineContext().ensureActive()
                    if (closed) return
                    postResult(result)
                }
            }
        } finally {
            if (activeConnection === connection) {
                activeConnection = null
            }
            connection.disconnect()
        }
    }

    private fun postResult(result: PhoneResult) {
        val connection = http.open("/v1/phone/results", connectTimeoutMillis, connectTimeoutMillis)
        try {
            connection.postJson(result.toJson().toString().toByteArray(Charsets.UTF_8))
            val responseCode = connection.responseCode
            if (responseCode !in 200..299) {
                throw IOException("Result endpoint returned HTTP $responseCode")
            }
        } finally {
            connection.disconnect()
        }
    }

    override fun close() {
        closed = true
        activeConnection?.disconnect()
    }

    private companion object {
        const val DEFAULT_CONNECT_TIMEOUT_MILLIS = 10_000
        const val DEFAULT_READ_TIMEOUT_MILLIS = 45_000
    }
}
