package gg.savecraft.mentat.session

import android.content.Context
import android.util.Base64
import androidx.test.core.app.ApplicationProvider
import gg.savecraft.mentat.BuildConfig
import gg.savecraft.mentat.core.CallContext
import gg.savecraft.mentat.core.HttpCommandStream
import gg.savecraft.mentat.core.HttpTokenEndpoint
import gg.savecraft.mentat.core.MentatHttp
import gg.savecraft.mentat.core.PhoneResult
import gg.savecraft.mentat.core.TokenFetchException
import gg.savecraft.mentat.core.WakeClient
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class AppSettingsTest {
    private lateinit var context: Context
    private val base = "https://example.test:8443/voice"
    private val token = "0123456789abcdef".repeat(4)

    @Before
    fun clearSettings() {
        context = ApplicationProvider.getApplicationContext()
        context.getSharedPreferences("mentat-settings", Context.MODE_PRIVATE).edit().clear().commit()
        AppSettings(context).saveDeviceToken("")
    }

    @Test
    fun usesBuildConfigDefaultWhenNoOverrideIsSaved() {
        assertEquals(BuildConfig.MENTAT_TOKEN_ENDPOINT, AppSettings(context).tokenEndpointUrl)
    }

    @Test
    fun savesAndReturnsTokenEndpointOverride() {
        val settings = AppSettings(context)

        settings.saveTokenEndpointUrl(" https://voice.example.com/token ")

        assertEquals("https://voice.example.com/token", settings.tokenEndpointUrl)
    }

    @Test
    fun blankOverrideRestoresBuildConfigDefault() {
        val settings = AppSettings(context)
        settings.saveTokenEndpointUrl("https://voice.example.com/token")

        settings.saveTokenEndpointUrl("   ")

        assertEquals(BuildConfig.MENTAT_TOKEN_ENDPOINT, settings.tokenEndpointUrl)
    }

    @Test
    fun enrollmentSurvivesRecreationRotatesAndClearsWithoutEnteringBackups() {
        val settings = AppSettings(context)
        settings.saveTokenEndpointUrl(base)
        assertNull(settings.deviceToken)
        settings.saveDeviceToken(token)

        val reopened = AppSettings(context)
        assertEquals(token, reopened.deviceToken)
        assertFalse(reopened.endpoint.toString().contains(token))
        val prefs = context.getSharedPreferences("mentat-settings", Context.MODE_PRIVATE)
        assertEquals(listOf(base), prefs.all.values.toList())
        assertTrue(context.noBackupFilesDir.resolve("device-enrollment").isFile)
        assertFalse(context.filesDir.resolve("device-enrollment").exists())

        reopened.saveDeviceToken("b".repeat(64))
        assertEquals("b".repeat(64), settings.deviceToken)
        settings.saveDeviceToken(" \t ")
        assertNull(reopened.deviceToken)
        assertFalse(context.noBackupFilesDir.resolve("device-enrollment").exists())
        assertEquals(base, reopened.tokenEndpointUrl)
    }

    @Test
    fun invalidTokenCannotOverwriteAnExistingEnrollmentOrAppearInErrors() {
        val settings = AppSettings(context)
        settings.saveTokenEndpointUrl(base)
        settings.saveDeviceToken(token)
        for (bad in listOf(token.uppercase(), token.drop(1), token + "0", "g".repeat(64), " $token", "$token\n")) {
            val failure = assertThrows(IllegalArgumentException::class.java) { settings.saveDeviceToken(bad) }
            assertFalse(failure.stackTraceToString().contains(bad))
            assertEquals(token, settings.deviceToken)
        }
    }

    @Test
    fun legacyEndpointsRemainConfigurableButCannotBeEnrolled() {
        val settings = AppSettings(context)
        for (bad in listOf(
            "http://example.test",
            "https:///missing-host",
            "https://username:password@example.test",
            "https://example.test:65536",
            "$base?query",
            "$base#fragment",
            "not a URL",
        )) {
            settings.saveTokenEndpointUrl(bad)
            assertEquals(bad, settings.tokenEndpointUrl)
            assertThrows(IllegalArgumentException::class.java) { settings.saveDeviceToken(token) }
            assertNull(settings.deviceToken)
        }
    }

    @Test
    fun changingEvenThePathClearsEnrollmentAndReturningDoesNotRestoreIt() {
        val settings = AppSettings(context)
        settings.saveTokenEndpointUrl(base)
        settings.saveDeviceToken(token)
        settings.saveTokenEndpointUrl(" $base ")
        assertEquals(token, settings.deviceToken)
        settings.saveTokenEndpointUrl("$base/")
        assertNull(settings.deviceToken)
        settings.saveTokenEndpointUrl(base)
        assertNull(settings.deviceToken)
        settings.saveDeviceToken(token)
        settings.saveTokenEndpointUrl("")
        assertNull(settings.deviceToken)
    }

    @Test
    fun mismatchedOrTruncatedEnrollmentDoesNotSilentlySelectLegacyMode() {
        val settings = AppSettings(context)
        settings.saveTokenEndpointUrl(base)
        settings.saveDeviceToken(token)
        val prefs = context.getSharedPreferences("mentat-settings", Context.MODE_PRIVATE)
        prefs.edit().putString("token-endpoint-url", "https://other.test").commit()
        assertNull(settings.deviceToken)
        assertNull(settings.endpoint)
        prefs.edit().putString("token-endpoint-url", base).commit()
        context.noBackupFilesDir.resolve("device-enrollment").writeBytes(byteArrayOf(0, 4, 1))
        assertNull(settings.endpoint)
        settings.saveDeviceToken("")
        assertEquals(base, settings.endpoint?.baseUrl)
        assertNull(settings.deviceToken)
    }
}

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class DeviceHttpTest {
    private val token = "0123456789abcdef".repeat(4)
    private val base = "https://phone.example.test:8443/prefix"
    private val id = "12345678-1234-4abc-9abc-123456789abc"
    private val win = """{"id":"$id","won":true}"""
    private val grant = """{"token":"jwt","room":"r","url":"wss://example.test","expires_at":"2030-01-01T00:00:00Z"}"""

    private fun audio(size: Int = 3_202) = ByteArray(size) { (it + 127).toByte() }

    @Test
    fun verificationSendsOneAuthenticatedJsonBodyEvenWithALegacyOfferOnWinOrLoss() {
        // One-sample startup, both padding lengths, and a full three-second ring.
        for ((size, quality) in listOf(3_202 to null, 3_204 to 0, 3_206 to 89, 99_200 to 100)) {
            for (won in listOf(false, true)) {
                val server = FakeServer()
                val pcm = audio(size)
                val offers = if (quality == null) emptyList() else listOf(id)
                val client = WakeClient(server.http { url ->
                    FakeConnection(url, 200, """{"won":$won,"id":"$id"}""", offers) {
                        assertArrayEquals(ByteArray(size), pcm)
                        val encoded = server.requests.single().largestWrite
                        assertTrue(encoded.size > size)
                        assertTrue(encoded.all { it == 0.toByte() })
                    }
                })
                val verdict = checkNotNull(client.verify(id, 0.75f, true, false, pcm, quality))
                assertEquals(id, verdict.id)
                assertEquals(won, verdict.won)
                val request = server.requests.single()
                assertAuthenticated(request, "POST", "/v1/wake/verify")
                assertEquals(3_000, request.connectTimeout)
                assertEquals(3_000, request.readTimeout)
                assertEquals("application/json", request.getRequestProperty("Content-Type"))
                assertEquals(request.bytes().size, request.length)
                val json = JSONObject(request.body())
                assertEquals(if (quality == null) 5 else 6, json.length())
                assertEquals(id, json.get("id"))
                assertEquals(0.75, (json.get("confidence") as Number).toDouble(), 0.00001)
                assertEquals(true, json.get("active"))
                assertEquals(false, json.get("headset"))
                if (quality == null) assertFalse(json.has("quality")) else assertEquals(quality, json.get("quality"))
                assertEquals(Base64.encodeToString(audio(size), Base64.NO_WRAP), json.get("pcm16le"))
            }
        }
    }

    @Test
    fun verificationNeverRetriesOrFallsBackOnInvalidVerdictsOrHttpErrors() {
        val failures = listOf(
            200 to win.replaceFirst("1234", "abcd"),
            200 to """{"won":true}""",
            200 to """{"id":"$id"}""",
            200 to """{"id":"$id","won":false,"extra":1}""",
            200 to """{"id":"$id","won":"false"}""",
            200 to """{"id":"$id","won":"true"}""",
            200 to """{"id":"$id","won":false,"won":true}""",
            200 to """{"id":"$id","won":true,"id":"$id"}""",
            200 to """{"id":"$id","won":1}""",
            200 to "broken",
            200 to win + win,
            200 to win + " ".repeat(4096),
            201 to win,
            307 to win,
            401 to win,
            404 to win,
            405 to win,
            500 to win,
        )
        for ((status, response) in failures) {
            val server = FakeServer()
            val client = WakeClient(server.http { FakeConnection(it, status, response, listOf(id)) })
            assertNull("HTTP $status, $response", client.verify(id, 1f, false, true, audio()))
            assertAuthenticated(server.requests.single(), "POST", "/v1/wake/verify")
        }
        val server = FakeServer()
        val timeout = WakeClient(server.http { url ->
            FakeConnection(url, 200, win) { throw SocketTimeoutException() }
        })
        assertNull(timeout.verify(id, 0f, false, false, audio()))
        assertAuthenticated(server.requests.single(), "POST", "/v1/wake/verify")
    }

    @Test
    fun failedConnectionNeverFallsBackAndClearsAudio() {
        var attempts = 0
        val client = WakeClient(MentatHttp(base, token) { url ->
            assertEquals("$base/v1/wake/verify", url.toString())
            attempts++
            throw SocketTimeoutException()
        })
        val pcm = audio()
        assertNull(client.verify(id, 0.5f, false, true, pcm))
        assertEquals(1, attempts)
        assertArrayEquals(ByteArray(pcm.size), pcm)
    }

    @Test
    fun enrollmentChangeDuringConnectPreventsSendingAudio() {
        val server = FakeServer()
        var enrolled = true
        val client = WakeClient(server.http {
            enrolled = false
            FakeConnection(it, 200, win)
        })
        val pcm = audio()
        assertNull(client.verify(id, 0.5f, false, true, pcm) { enrolled })
        assertArrayEquals(ByteArray(pcm.size), pcm)
        val request = server.requests.single()
        assertTrue(request.disconnected)
        assertEquals("", request.body())
    }

    @Test
    fun rejectsInvalidAudioMetadataAndCredentialsBeforeOpeningAConnection() {
        val server = FakeServer()
        val http = server.http { throw AssertionError("Unexpected connection") }
        val client = WakeClient(http)
        for (size in listOf(0, 2, 3_198, 3_200, 3_201, 3_203, 99_199, 99_201, 99_202)) {
            val pcm = audio(size)
            assertNull(client.verify(id, 0.5f, false, false, pcm))
            assertArrayEquals(ByteArray(size), pcm)
        }
        for (confidence in listOf(-0.1f, 1.01f, Float.NaN, Float.POSITIVE_INFINITY)) {
            assertNull(client.verify(id, confidence, false, false, audio()))
        }
        for (quality in listOf(-1, 101)) {
            assertNull(client.verify(id, 0.5f, false, false, audio(), quality))
        }
        for (bad in listOf("", id.uppercase(), id.replace("-4", "-3"), id.replace("-9", "-0"), "$id\n")) {
            assertNull(client.verify(bad, 0.5f, false, false, audio()))
            assertThrows(TokenFetchException::class.java) { voice(http, bad).fetch() }
        }
        val legacy = server.http(deviceToken = null) { throw AssertionError("Unexpected connection") }
        assertNull(WakeClient(legacy).verify(id, 0.5f, false, false, audio()))
        assertThrows(TokenFetchException::class.java) { voice(legacy, id).fetch() }

        for ((url, credential) in listOf(
            "http://phone.example.test" to token,
            "$base?path=" to token,
            "https://name@phone.example.test" to token,
            base to "",
            base to token.uppercase(),
            base to "$token\r\n",
        )) {
            val invalid = server.http(url, credential) { throw AssertionError("Unexpected connection") }
            assertNull(WakeClient(invalid).verify(id, 0.5f, false, false, audio()))
            assertThrows(TokenFetchException::class.java) { voice(invalid, null).fetch() }
            assertThrows(IllegalArgumentException::class.java) { HttpCommandStream(url, deviceToken = credential) }
        }
    }

    @Test
    fun voiceAddsWakeIdOnlyForWinnerAndPreservesManualAndLegacyRequests() {
        val server = FakeServer()
        val http = server.http { FakeConnection(it, 200, grant) }
        assertEquals("jwt", voice(http, id).fetch(CallContext("UTC", null, false)).token)
        assertEquals("jwt", voice(http, null).fetch().token)
        val legacy = server.http("http://legacy.test", null) { FakeConnection(it, 200, grant) }
        assertEquals("jwt", voice(legacy, null).fetch().token)

        val (wake, manual, old) = server.requests
        assertAuthenticated(wake, "POST", "/v1/voice/token", id)
        assertEquals("UTC", JSONObject(wake.body()).getJSONObject("context").getString("time_zone"))
        assertAuthenticated(manual, "POST", "/v1/voice/token")
        assertEquals("", manual.body())
        assertNull(old.getRequestProperty("Authorization"))
        assertNull(old.getRequestProperty("X-Mentat-Wake"))
        assertEquals("", old.body())
    }

    @Test
    fun voiceRejectsRedirectsAndDoesNotExposeReflectedCredentialsInErrors() {
        for (status in listOf(200, 307, 401)) {
            val server = FakeServer()
            val http = server.http { FakeConnection(it, status, token) }
            val failure = assertThrows(TokenFetchException::class.java) { voice(http, null).fetch() }
            assertFalse(failure.stackTraceToString().contains(token))
            assertAuthenticated(server.requests.single(), "POST", "/v1/voice/token")
        }
    }

    @Test
    fun commandsReconnectAndPostAuthenticatedResultsWithoutFollowingRedirects() = runBlocking {
        val server = FakeServer()
        val line = """{"id":"c","kind":"location","expires_at":"2030-01-01T00:00:00Z"}"""
        lateinit var stream: HttpCommandStream
        val http = server.http { url ->
            when (server.requests.size) {
                0 -> FakeConnection(url, 302, line)
                1 -> FakeConnection(url, 200, line)
                2 -> FakeConnection(url, 204, "") { stream.close() }
                else -> throw AssertionError("Unexpected request")
            }
        }
        stream = HttpCommandStream(http, 1000, 2000) { attempt ->
            assertEquals("Only the redirect should trigger a retry", 0, attempt)
            0L
        }
        var handled = 0
        stream.run {
            handled++
            PhoneResult(requireNotNull(it.id), "ok", "done")
        }
        assertEquals(1, handled)
        val (redirect, commands, results) = server.requests
        assertAuthenticated(redirect, "GET", "/v1/phone/commands")
        assertAuthenticated(commands, "GET", "/v1/phone/commands")
        assertEquals("1", commands.getRequestProperty("X-Mentat-Phone"))
        assertEquals("application/x-ndjson", commands.getRequestProperty("Accept"))
        assertAuthenticated(results, "POST", "/v1/phone/results")
        assertEquals("c", JSONObject(results.body()).getString("id"))
    }

    private fun voice(http: MentatHttp, wakeId: String?) = HttpTokenEndpoint(http, 1000, 2000, 4096, wakeId)

    private fun assertAuthenticated(request: FakeConnection, method: String, path: String, wake: String? = null) {
        assertEquals(method, request.requestMethod)
        assertEquals(base + path, request.url.toString())
        assertEquals("Bearer $token", request.getRequestProperty("Authorization"))
        assertEquals(wake, request.getRequestProperty("X-Mentat-Wake"))
        assertFalse(request.body().contains(token))
        assertFalse(request.instanceFollowRedirects)
        assertFalse(request.useCaches)
        assertTrue(request.connectTimeout in 1..10_000)
        assertTrue(request.readTimeout in 1..10_000)
        assertTrue(request.disconnected)
    }

    private inner class FakeServer {
        val requests = mutableListOf<FakeConnection>()

        fun http(
            url: String = "$base/",
            deviceToken: String? = token,
            respond: (URL) -> FakeConnection,
        ) = MentatHttp(url, deviceToken) { target -> respond(target).also { requests.add(it) } }
    }

    private class FakeConnection(
        url: URL,
        private val status: Int,
        private val response: String,
        private val offers: List<String> = emptyList(),
        private val onResponse: () -> Unit = {},
    ) : HttpURLConnection(url) {
        var largestWrite = ByteArray(0)
            private set
        private val output: ByteArrayOutputStream = object : ByteArrayOutputStream() {
            override fun write(bytes: ByteArray, offset: Int, length: Int) {
                if (bytes.size > largestWrite.size) largestWrite = bytes
                super.write(bytes, offset, length)
            }
        }
        var disconnected = false
        val length get() = fixedContentLength
        fun bytes() = output.toByteArray()
        fun body() = output.toString("UTF-8")
        override fun getHeaderFields() =
            if (offers.isEmpty()) emptyMap() else mapOf("x-mentat-WAKE-clip" to offers)
        override fun connect() = Unit
        override fun disconnect() { disconnected = true }
        override fun usingProxy() = false
        override fun getOutputStream() = output
        override fun getInputStream() = response.byteInputStream()
        override fun getResponseCode(): Int {
            onResponse()
            return status
        }
    }
}
