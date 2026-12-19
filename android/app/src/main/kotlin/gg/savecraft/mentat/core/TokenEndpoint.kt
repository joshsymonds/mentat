package gg.savecraft.mentat.core

import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URI
import java.net.URISyntaxException
import java.net.URL
import java.time.Instant
import org.json.JSONObject

data class TokenGrant(
    val token: String,
    val room: String,
    val url: String,
    val expiresAt: String,
)

interface TokenEndpoint {
    fun fetch(context: CallContext? = null): TokenGrant
}

class TokenFetchException(
    message: String,
    cause: Throwable? = null,
) : Exception(message, cause)

class HttpTokenEndpoint internal constructor(
    private val http: MentatHttp,
    val connectTimeoutMillis: Int,
    val readTimeoutMillis: Int,
    val maxResponseBytes: Int,
    private val wakeId: String?,
) : TokenEndpoint {
    constructor(
        baseUrl: String,
        connectTimeoutMillis: Int = DEFAULT_TIMEOUT_MILLIS,
        readTimeoutMillis: Int = DEFAULT_TIMEOUT_MILLIS,
        maxResponseBytes: Int = DEFAULT_MAX_RESPONSE_BYTES,
        deviceToken: String? = null,
        wakeId: String? = null,
    ) : this(MentatHttp(baseUrl, deviceToken), connectTimeoutMillis, readTimeoutMillis, maxResponseBytes, wakeId)

    override fun fetch(context: CallContext?): TokenGrant {
        var connection: HttpURLConnection? = null
        val body = context?.toRequestBody()?.toByteArray(Charsets.UTF_8) ?: ByteArray(0)
        try {
            require(wakeId == null || (http.registered && WAKE_ID.matches(wakeId)))
            connection = http.open("/v1/voice/token", connectTimeoutMillis, readTimeoutMillis)
            if (wakeId != null) connection.setRequestProperty("X-Mentat-Wake", wakeId)
            connection.postJson(body)

            val status = connection.responseCode
            if (status != HttpURLConnection.HTTP_OK) {
                connection.errorStream?.close()
                throw TokenFetchException("Token endpoint returned HTTP $status")
            }

            val body = connection.inputStream.use(::readBounded)
            return parseGrant(body)
        } catch (exception: TokenFetchException) {
            throw exception
        } catch (exception: Exception) {
            throw TokenFetchException("Token request failed", exception.takeUnless { http.registered })
        } finally {
            connection?.disconnect()
        }
    }

    private fun readBounded(stream: InputStream): String {
        val body = ByteArrayOutputStream()
        val chunk = ByteArray(CHUNK_BYTES)
        while (true) {
            val read = stream.read(chunk)
            if (read == -1) {
                return body.toString(Charsets.UTF_8.name())
            }
            if (body.size() + read > maxResponseBytes) {
                throw TokenFetchException("Token response exceeded $maxResponseBytes bytes")
            }
            body.write(chunk, 0, read)
        }
    }

    private fun parseGrant(body: String): TokenGrant {
        try {
            val json = JSONObject(body)
            val url = json.getString("url")
            val expiresAt = json.getString("expires_at")
            val scheme = URI.create(url).scheme
            if (scheme != "ws" && scheme != "wss") {
                throw IllegalArgumentException("Token URL must use ws or wss")
            }
            Instant.parse(expiresAt)

            return TokenGrant(
                token = json.getString("token"),
                room = json.getString("room"),
                url = url,
                expiresAt = expiresAt,
            )
        } catch (exception: Exception) {
            throw TokenFetchException("Invalid token response", exception.takeUnless { http.registered })
        }
    }

    private companion object {
        const val DEFAULT_TIMEOUT_MILLIS = 10_000
        const val DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024
        const val CHUNK_BYTES = 8 * 1024
    }
}

private val DEVICE_TOKEN = Regex("[0-9a-f]{64}")
internal val WAKE_ID = Regex("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

internal fun requireEnrollment(baseUrl: String, token: String) {
    require(DEVICE_TOKEN.matches(token)) { "Expected a 64-character lowercase hex device token" }
    val uri = try {
        URI(baseUrl)
    } catch (_: URISyntaxException) {
        null
    }
    require(
        uri != null && uri.scheme.equals("https", ignoreCase = true) &&
            !uri.host.isNullOrBlank() && uri.rawUserInfo == null &&
            uri.rawQuery == null && uri.rawFragment == null &&
            (uri.port == -1 || uri.port in 1..65535),
    ) { "Enrollment requires an HTTPS base URL without credentials, query or fragment" }
}

/** One credential and its fixed base. Only the app supplies request paths. */
internal class MentatHttp(
    private val baseUrl: String,
    private val deviceToken: String?,
    private val connect: (URL) -> HttpURLConnection = { it.openConnection() as HttpURLConnection },
) {
    val registered: Boolean get() = deviceToken != null

    fun validate() {
        if (deviceToken != null) requireEnrollment(baseUrl, deviceToken)
    }

    fun open(path: String, connectMillis: Int, readMillis: Int): HttpURLConnection {
        validate()
        return connect(URL("${baseUrl.trimEnd('/')}$path")).apply {
            instanceFollowRedirects = false
            useCaches = false
            connectTimeout = connectMillis
            readTimeout = readMillis
            if (deviceToken != null) setRequestProperty("Authorization", "Bearer $deviceToken")
        }
    }
}

internal fun HttpURLConnection.postJson(body: ByteArray) {
    requestMethod = "POST"
    doOutput = true
    if (body.isNotEmpty()) setRequestProperty("Content-Type", "application/json")
    setFixedLengthStreamingMode(body.size)
    outputStream.use { it.write(body) }
}
