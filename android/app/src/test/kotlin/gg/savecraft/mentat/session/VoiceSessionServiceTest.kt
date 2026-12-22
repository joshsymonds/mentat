package gg.savecraft.mentat.session

import android.Manifest
import android.app.Application
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.media.AudioDeviceInfo
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.test.core.app.ApplicationProvider
import gg.savecraft.mentat.core.CallContext
import gg.savecraft.mentat.core.SessionState
import gg.savecraft.mentat.core.TokenEndpoint
import gg.savecraft.mentat.core.TokenFetchException
import gg.savecraft.mentat.core.TokenGrant
import gg.savecraft.mentat.core.TranscriptSegment
import gg.savecraft.mentat.core.WakeVerdict
import java.util.Collections
import java.util.UUID
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows
import org.robolectric.annotation.Config

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class VoiceSessionServiceTest {
    private val scope = CoroutineScope(Dispatchers.Unconfined)

    class ManualService : VoiceSessionService() {
        fun endpoint() = tokenEndpoint()
    }

    @Test
    fun registeredManualCallChecksTheLockAtFetchTime() {
        val service = Robolectric.buildService(ManualService::class.java).get()
        val settings = AppSettings(service)
        val endpoint = service.endpoint()
        settings.saveDeviceToken("1".repeat(64))
        val keyguard = Shadows.shadowOf(service.getSystemService(KeyguardManager::class.java))
        try {
            keyguard.setIsDeviceLocked(true)
            val error = assertThrows(TokenFetchException::class.java) { endpoint.fetch() }
            assertTrue(error.message.orEmpty().contains("Unlock"))
        } finally {
            settings.saveDeviceToken("")
            keyguard.setIsDeviceLocked(false)
        }
    }

    @Test
    fun happyPathFetchesTokenConnectsAndPublishesMicrophone() = runBlocking {
        val liveKit = FakeLiveKitSession()
        val service = controller(liveKit)

        service.start()
        liveKit.events.emit(LiveKitEvent.Connected)

        assertEquals(SessionState.Live, service.state.value)
        assertEquals("wss://voice.example.com" to "token", liveKit.connection)
        assertTrue(liveKit.callOrder.indexOf("buffer-start") < liveKit.callOrder.indexOf("chime"))
        assertTrue(liveKit.callOrder.indexOf("buffer-start") < liveKit.callOrder.indexOf("connect"))
        assertTrue(liveKit.callOrder.indexOf("connect") < liveKit.callOrder.indexOf("mic"))
        assertTrue(liveKit.callOrder.indexOf("mic") < liveKit.callOrder.indexOf("buffer-end"))
        assertTrue(liveKit.microphoneEnabled.value)
        assertTrue(service.micEnabled.value)
    }

    @Test
    fun manualAssistCapturesWordsDuringTheChime() = runBlocking {
        val callOrder = Collections.synchronizedList(mutableListOf<String>())
        val chimeCompletion = CompletableDeferred<Unit>()
        val captureStarted = CompletableDeferred<Unit>()
        val liveKit = FakeLiveKitSession(
            callOrder = callOrder,
            chimeCompletion = chimeCompletion,
            captureStarted = captureStarted,
        )
        val endpoint = RecordingTokenEndpoint(callOrder)
        val service = controller(liveKit, endpoint, tokenDispatcher = ImmediateDispatcher())
        val start = async { service.start() }

        withTimeout(2_000) { captureStarted.await() }
        assertTrue(liveKit.chimePlaying)
        assertEquals(listOf("fetch", "buffer-start", "chime"), callOrder.toList())
        liveKit.speakQuestion("Navigate me to Best Price Auto Glass")

        chimeCompletion.complete(Unit)
        start.await()

        assertEquals("Navigate me to Best Price Auto Glass", liveKit.questionDeliveredAtConnect)
        assertTrue(callOrder.indexOf("chime-complete") < callOrder.indexOf("connect"))
        assertEquals("wss://voice.example.com" to "token", liveKit.connection)
    }

    @Test
    fun handsFreeWakeStillRequiresTheChimeBeforeRecording() = runBlocking {
        val liveKit = FakeLiveKitSession()
        controller(liveKit, requireChime = true).start()
        assertTrue(liveKit.callOrder.indexOf("chime-complete") < liveKit.callOrder.indexOf("buffer-start"))

        val failed = FakeLiveKitSession(chimeFailure = IllegalStateException("no chime"))
        controller(failed, requireChime = true).start()
        assertFalse("buffer-start" in failed.callOrder)
    }

    @Test
    fun manualChimeFailureStillConnects() = runBlocking {
        val callOrder = Collections.synchronizedList(mutableListOf<String>())
        val fetchStarted = kotlinx.coroutines.CompletableDeferred<Unit>()
        val liveKit = FakeLiveKitSession(
            callOrder = callOrder,
            chimeFailure = IllegalStateException("chime unavailable"),
        )
        val endpoint = RecordingTokenEndpoint(callOrder) { fetchStarted.complete(Unit) }
        val service = controller(liveKit, endpoint)

        service.start()
        withTimeout(2_000) { fetchStarted.await() }

        assertTrue(callOrder.indexOf("buffer-start") < callOrder.indexOf("chime"))
        assertTrue(callOrder.indexOf("buffer-start") < callOrder.indexOf("connect"))
        assertEquals("wss://voice.example.com" to "token", liveKit.connection)
        assertFalse(service.state.value is SessionState.Failed)
    }

    @Test
    fun questionSpokenDuringPreconnectCaptureReachesTheConnectedSession() = runBlocking {
        val captureStarted = CompletableDeferred<Unit>()
        val allowConnect = CompletableDeferred<Unit>()
        val liveKit = FakeLiveKitSession(
            captureStarted = captureStarted,
            connectGate = allowConnect,
        )
        val service = controller(liveKit)
        val start = async { service.start() }

        withTimeout(2_000) { captureStarted.await() }
        liveKit.speakQuestion("Hey Mentat, what's next?")
        allowConnect.complete(Unit)
        start.await()

        assertEquals("wss://voice.example.com" to "token", liveKit.connection)
        assertEquals("Hey Mentat, what's next?", liveKit.questionDeliveredAtConnect)
    }

    @Test
    fun tokenFailureFailsTheSession() = runBlocking {
        val service = controller(FakeLiveKitSession(), FailingTokenEndpoint)

        service.start()

        assertEquals(SessionState.Failed("Token request failed"), service.state.value)
    }

    @Test
    fun disconnectBeforeRoomConnectedFailsInsteadOfHanging() = runBlocking {
        val liveKit = FakeLiveKitSession()
        val service = controller(liveKit)
        service.start()
        assertEquals(SessionState.Connecting, service.state.value)
        liveKit.events.emit(LiveKitEvent.Disconnected("CONNECTION_TIMEOUT", graceful = false))
        assertEquals(SessionState.Failed("CONNECTION_TIMEOUT"), service.state.value)
    }

    @Test
    fun connectionFailureFailsTheSession() = runBlocking {
        val liveKit = FakeLiveKitSession(connectFailure = IllegalStateException("connection refused"))
        val service = controller(liveKit)

        service.start()

        assertEquals(SessionState.Failed("connection refused"), service.state.value)
        assertTrue(liveKit.callOrder.indexOf("buffer-start") < liveKit.callOrder.indexOf("chime"))
        assertTrue(liveKit.callOrder.indexOf("buffer-start") < liveKit.callOrder.indexOf("connect"))
        assertTrue(liveKit.callOrder.indexOf("connect") < liveKit.callOrder.indexOf("buffer-end"))
    }

    @Test
    fun microphonePublishFailureAfterConnectionFailsTheSession() = runBlocking {
        val liveKit = FakeLiveKitSession(
            connectEvent = LiveKitEvent.Connected,
            setMicFailure = IllegalStateException("microphone rejected"),
        )
        val service = controller(liveKit)

        service.start()

        assertEquals(SessionState.Failed("microphone rejected"), service.state.value)
    }

    @Test
    fun startForegroundFailureFailsTheSessionAndStopsTheService() {
        FailingForegroundService.stopped = false
        val service = Robolectric.buildService(FailingForegroundService::class.java).create().get()

        service.onStartCommand(Intent(), 0, 1)

        assertEquals(SessionState.Failed("notification rejected"), service.state.value)
        assertTrue(FailingForegroundService.stopped)
    }

    @Test
    fun endDisconnectsClosesAndStopsTheService() = runBlocking {
        val liveKit = FakeLiveKitSession()
        var stopped = false
        val service = controller(liveKit, stopService = { stopped = true })

        service.start()
        liveKit.events.emit(LiveKitEvent.Connected)
        service.end()

        assertTrue(liveKit.closed)
        assertTrue(stopped)
        assertEquals(SessionState.Ended, service.state.value)
    }

    @Test
    fun destroyingTheServiceClosesTheLiveKitSession() {
        FakeLiveKitVoiceSessionService.liveKit = FakeLiveKitSession()
        val service = Robolectric.buildService(FakeLiveKitVoiceSessionService::class.java).create().get()

        service.onDestroy()

        assertTrue(FakeLiveKitVoiceSessionService.liveKit.closed)
    }

    @Test
    fun endStopsTheServiceEvenWhenDisconnectFails() = runBlocking {
        val liveKit = FakeLiveKitSession()
        liveKit.disconnectFailure = IllegalStateException("disconnect failed")
        var stopped = false
        val service = controller(liveKit, stopService = { stopped = true })

        service.start()
        liveKit.events.emit(LiveKitEvent.Connected)
        val thrown = runCatching { service.end() }.exceptionOrNull()

        assertEquals("disconnect failed", thrown?.message)
        assertTrue(liveKit.closed)
        assertTrue(stopped)
    }

    @Test
    fun endStopsTheServiceEvenWhenClosingTheLiveKitSessionFails() = runBlocking {
        val liveKit = FakeLiveKitSession()
        liveKit.closeFailure = IllegalStateException("close failed")
        var stopped = false
        val service = controller(liveKit, stopService = { stopped = true })

        service.start()
        liveKit.events.emit(LiveKitEvent.Connected)
        val thrown = runCatching { service.end() }.exceptionOrNull()

        assertEquals("close failed", thrown?.message)
        assertTrue(liveKit.disconnected)
        assertTrue(stopped)
    }

    @Test
    fun endStopsTheForegroundEvenWhenTheSessionFailsToClose() {
        val liveKit = FakeLiveKitSession()
        liveKit.closeFailure = IllegalStateException("close failed")
        FakeLiveKitVoiceSessionService.liveKit = liveKit
        val service = Robolectric.buildService(FakeLiveKitVoiceSessionService::class.java).create().get()

        service.end()

        assertTrue(liveKit.disconnected)
        assertTrue(Shadows.shadowOf(service).isForegroundStopped)
    }

    @Test
    fun destroyingTheServiceCancelsItsScopeEvenWhenClosingFails() {
        val liveKit = FakeLiveKitSession()
        liveKit.closeFailure = IllegalStateException("close failed")
        FakeLiveKitVoiceSessionService.liveKit = liveKit
        val service = Robolectric.buildService(FakeLiveKitVoiceSessionService::class.java).create().get()

        val thrown = runCatching { service.onDestroy() }.exceptionOrNull()

        assertEquals("close failed", thrown?.message)
        assertTrue(liveKit.closed)
        // A cancelled scope no longer dispatches work, so the microphone request is dropped.
        service.mute(false)
        assertFalse(liveKit.microphoneEnabled.value)
    }

    @Test
    fun gracefulRemoteDisconnectEndsTheSessionWithoutReconnecting() = runBlocking {
        val liveKit = FakeLiveKitSession()
        var stopped = false
        val states = mutableListOf<SessionState>()
        val service = controller(liveKit, stopService = { stopped = true })
        val stateJob = launch(start = CoroutineStart.UNDISPATCHED) {
            service.state.collect(states::add)
        }

        service.start()
        liveKit.events.emit(LiveKitEvent.Connected)
        liveKit.events.emit(LiveKitEvent.Disconnected("ROOM_DELETED", graceful = true))
        stateJob.cancel()

        assertEquals(SessionState.Ended, service.state.value)
        assertFalse(states.contains(SessionState.Reconnecting))
        assertTrue(stopped)
        assertFalse(liveKit.disconnected)
        assertTrue(liveKit.closed)
    }

    @Test
    fun terminalDisconnectFromLiveFailsTheSession() = runBlocking {
        val liveKit = FakeLiveKitSession()
        val service = controller(liveKit)

        service.start()
        liveKit.events.emit(LiveKitEvent.Connected)
        liveKit.events.emit(LiveKitEvent.Disconnected("server closed", graceful = false))

        assertEquals(SessionState.Failed("server closed"), service.state.value)
    }

    @Test
    fun muteAndTranscriptionUpdateTheExposedFlows() = runBlocking {
        val liveKit = FakeLiveKitSession()
        val service = controller(liveKit)

        service.start()
        service.mute(true)
        liveKit.transcripts.emit(
            TranscriptSegment("one", "agent", "Hel", final = false),
        )
        liveKit.transcripts.emit(
            TranscriptSegment("one", "agent", "Hello", final = true),
        )

        assertFalse(liveKit.microphoneEnabled.value)
        assertFalse(service.micEnabled.value)
        assertEquals(
            listOf(TranscriptSegment("one", "agent", "Hello", final = true)),
            service.transcript.value,
        )
    }

    @Test
    fun muteFailureKeepsTheAuthoritativeMicrophoneState() = runBlocking {
        val liveKit = FakeLiveKitSession()
        val service = controller(liveKit)
        service.start()
        liveKit.setMicFailure = IllegalStateException("microphone rejected")

        service.mute(true)

        assertTrue(service.micEnabled.value)
        assertTrue(liveKit.microphoneEnabled.value)
    }

    @Test
    fun callContextRidesWithTheTokenRequest() = runBlocking {
        val context = CallContext(timeZone = "America/Los_Angeles", location = null, driving = true)
        val endpoint = RecordingTokenEndpoint()

        controller(FakeLiveKitSession(), endpoint, callContext = { context }).start()

        assertEquals(listOf<CallContext?>(context), endpoint.contexts)
    }

    @Test
    fun unreadableCallContextStillFetchesATokenWithoutOne() = runBlocking {
        val endpoint = RecordingTokenEndpoint()
        val liveKit = FakeLiveKitSession()

        controller(liveKit, endpoint, callContext = { throw SecurityException("no location") }).start()

        assertEquals(listOf<CallContext?>(null), endpoint.contexts)
        assertEquals("wss://voice.example.com" to "token", liveKit.connection)
    }

    private fun controller(
        liveKitSession: FakeLiveKitSession,
        tokenEndpoint: TokenEndpoint = FakeTokenEndpoint,
        stopService: () -> Unit = {},
        callContext: () -> CallContext? = { null },
        tokenDispatcher: CoroutineDispatcher = Dispatchers.IO,
        requireChime: Boolean = false,
    ) = VoiceSessionController(
        tokenEndpoint = tokenEndpoint,
        liveKitSession = liveKitSession,
        stopService = stopService,
        scope = scope,
        callContext = callContext,
        tokenDispatcher = tokenDispatcher,
        requireChime = requireChime,
    )

    private class ImmediateDispatcher : CoroutineDispatcher() {
        override fun isDispatchNeeded(context: kotlin.coroutines.CoroutineContext): Boolean = false

        override fun dispatch(context: kotlin.coroutines.CoroutineContext, block: Runnable) {
            block.run()
        }
    }

    private class RecordingTokenEndpoint(
        private val callOrder: MutableList<String> = mutableListOf(),
        private val onFetch: () -> Unit = {},
    ) : TokenEndpoint {
        val contexts = mutableListOf<CallContext?>()

        override fun fetch(context: CallContext?): TokenGrant {
            callOrder += "fetch"
            onFetch()
            contexts += context
            return FakeTokenEndpoint.fetch(context)
        }
    }

    private object FakeTokenEndpoint : TokenEndpoint {
        override fun fetch(context: CallContext?) = TokenGrant(
            token = "token",
            room = "room",
            url = "wss://voice.example.com",
            expiresAt = "2026-08-19T16:00:00Z",
        )
    }

    private object FailingTokenEndpoint : TokenEndpoint {
        override fun fetch(context: CallContext?): TokenGrant = throw TokenFetchException("Token request failed")
    }

    class FakeLiveKitSession(
        private val connectEvent: LiveKitEvent? = null,
        private val connectFailure: Exception? = null,
        var setMicFailure: Exception? = null,
        var disconnectFailure: Exception? = null,
        var closeFailure: Exception? = null,
        val callOrder: MutableList<String> = mutableListOf(),
        private val chimeFailure: Exception? = null,
        private val chimeCompletion: CompletableDeferred<Unit>? = null,
        private val captureStarted: CompletableDeferred<Unit>? = null,
        private val connectGate: CompletableDeferred<Unit>? = null,
    ) : LiveKitSession {
        override val events = MutableSharedFlow<LiveKitEvent>()
        override val transcripts = MutableSharedFlow<TranscriptSegment>()
        val microphoneEnabled = MutableStateFlow(false)
        var connection: Pair<String, String>? = null
        var questionDeliveredAtConnect: String? = null
        var chimePlaying = false
            private set
        private var capturingPreconnectAudio = false
        private val capturedAudio = mutableListOf<String>()
        var disconnected = false
        var closed = false

        override suspend fun withPreconnectAudio(operation: suspend () -> Unit) {
            callOrder += "buffer-start"
            capturingPreconnectAudio = true
            captureStarted?.complete(Unit)
            try {
                operation()
            } finally {
                capturingPreconnectAudio = false
                callOrder += "buffer-end"
            }
        }

        override suspend fun playListeningChime() {
            callOrder += "chime"
            chimeFailure?.let { throw it }
            chimePlaying = true
            try {
                chimeCompletion?.await()
                callOrder += "chime-complete"
            } finally {
                chimePlaying = false
            }
        }

        fun speakQuestion(text: String) {
            check(capturingPreconnectAudio) { "Question was spoken outside preconnect capture" }
            capturedAudio += text
        }

        override suspend fun connect(url: String, token: String) {
            callOrder += "connect"
            connectFailure?.let { throw it }
            connectGate?.await()
            connection = url to token
            questionDeliveredAtConnect = capturedAudio.joinToString("")
            connectEvent?.let { events.emit(it) }
        }


        override suspend fun setMicEnabled(enabled: Boolean) {
            callOrder += "mic"
            setMicFailure?.let { throw it }
            microphoneEnabled.value = enabled
        }

        override suspend fun disconnect() {
            disconnected = true
            disconnectFailure?.let { throw it }
        }

        override fun close() {
            closed = true
            closeFailure?.let { throw it }
        }
    }

    class FailingForegroundService : VoiceSessionService() {
        override fun liveKitSession(): LiveKitSession = FakeLiveKitSession()

        override fun startForegroundNotification() {
            throw IllegalStateException("notification rejected")
        }

        override fun stopVoiceService() {
            stopped = true
        }

        companion object {
            var stopped = false
        }
    }

    class FakeLiveKitVoiceSessionService : VoiceSessionService() {
        override fun tokenEndpoint(): TokenEndpoint = FakeTokenEndpoint

        override fun liveKitSession(): LiveKitSession = liveKit

        override fun startForegroundNotification() {}

        companion object {
            lateinit var liveKit: FakeLiveKitSession
        }
    }
}

@OptIn(ExperimentalCoroutinesApi::class)
class WakeListenerTest {
    private val hit = WakeDetection(0.875f, active = true, headset = false)
    private val grant = object : TokenEndpoint {
        override fun fetch(context: CallContext?) =
            TokenGrant("test-token", "room", "wss://example.test", "2999-01-01T00:00:00Z")
    }

    private fun detection(clip: WakeClip): WakeDetection {
        clip.add(shortArrayOf(7), 1)
        clip.addTail(ShortArray(1_600) { 9 }, 1_600)
        return hit
    }

    @Test
    fun partialPcmReadsUseActualCountAndClearTheReusableBuffer() = runTest {
        lateinit var buffer: ShortArray
        var reads = 0
        val sizes = mutableListOf<Int>()
        val result = readWakeFrames(
            clip = WakeClip(),
            read = { frame, limit ->
                buffer = frame
                frame[0] = 123
                when (++reads) {
                    1 -> 0
                    2 -> 320
                    3 -> 17
                    else -> limit
                }
            },
            process = { frame, size ->
                assertSame(buffer, frame)
                assertEquals(123.toShort(), frame[0])
                sizes += size
                if (size == 17) hit.confidence else null
            },
            available = { true },
            now = { currentTime },
        )
        assertEquals(hit.confidence, checkNotNull(result), 0f)
        assertEquals(listOf(320, 17), sizes)
        assertTrue(buffer.all { it == 0.toShort() })
        assertEquals(20L, currentTime)
    }

    @Test
    fun lostAudioDiscardsTheHitAndStalledReadsAreBounded() = runTest {
        var free = true
        val result = readWakeFrames(
            clip = WakeClip(),
            read = { _, _ -> 12 },
            process = { _, _ ->
                free = false
                hit.confidence
            },
            available = { free },
            now = { currentTime },
        )
        assertNull(result)
        for (code in listOf(-6, 0)) {
            val error = runCatching {
                readWakeFrames({ _, _ -> code }, { _, _ -> error("invalid PCM") }, { true }, WakeClip(), { currentTime })
            }.exceptionOrNull()
            assertTrue(error is IllegalStateException)
        }
        assertEquals(2_000L, currentTime)
    }

    @Test
    fun onlyHeadsetRoutesAndConfiguredHttpsDevicesQualify() {
        assertFalse(isHeadset(null))
        assertFalse(isHeadset(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER))
        assertFalse(isHeadset(AudioDeviceInfo.TYPE_BUILTIN_MIC))
        assertTrue(isHeadset(AudioDeviceInfo.TYPE_USB_HEADSET))
        assertTrue(isHeadset(AudioDeviceInfo.TYPE_WIRED_HEADSET))
        assertTrue(isHeadset(AudioDeviceInfo.TYPE_BLE_HEADSET))
        val token = "ab".repeat(32)
        assertTrue(validWakeSettings("https://example.test:443/prefix", token))
        assertFalse(validWakeSettings("http://example.test", token))
        assertFalse(validWakeSettings("https://user@example.test", token))
        assertFalse(validWakeSettings("https://example.test", token.uppercase()))
        assertFalse(validWakeSettings("https://example.test", token.drop(1)))
    }

    @Test
    fun onlyAWinningVerificationStartsOneRoomWithItsOwnIdThenDetectionResumes() = runTest {
        val ids = mutableListOf<String>()
        val calls = mutableListOf<String>()
        val finish = CompletableDeferred<Unit>()
        val loop = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { detection(it) },
            verify = { id, detection, pcm ->
                assertEquals(3_202, pcm.size)
                assertEquals(hit, detection)
                assertEquals(4, UUID.fromString(id).version())
                assertEquals(id, UUID.fromString(id).toString())
                ids += id
                WakeVerdict(id, won = ids.size == 2)
            },
            converse = { id ->
                calls += id
                finish.await()
            },
        )
        backgroundScope.launch { loop.run() }
        advanceTimeBy(3_000)
        assertEquals(1, ids.size)
        assertTrue(calls.isEmpty())
        runCurrent()
        assertEquals(listOf(ids[1]), calls)
        advanceTimeBy(60_000)
        assertEquals(2, ids.size)
        finish.complete(Unit)
        advanceTimeBy(3_001)
        assertEquals(3, ids.distinct().size)
        assertEquals(1, calls.size)
    }

    @Test
    fun slowWinnerIsIgnoredAndNeverOverlapsTheNextVerification() = runTest {
        var requests = 0
        var calls = 0
        val loop = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { detection(it) },
            verify = { id, _, _ ->
                requests++
                withContext(NonCancellable) { delay(10_000) }
                WakeVerdict(id, won = true)
            },
            converse = { calls++ },
        )
        backgroundScope.launch { loop.run() }
        advanceTimeBy(10_000)
        assertEquals(1, requests)
        advanceTimeBy(1_001)
        assertEquals(2, requests)
        assertEquals(0, calls)
    }

    @Test
    fun busyAudioBlocksRecordingAndAlsoInvalidatesAWinner() = runTest {
        var free = false
        var recordings = 0
        val loop = WakeListener(
            serviceScope = backgroundScope,
            available = { free },
            detect = {
                recordings++
                detection(it)
            },
            verify = { id, _, _ ->
                free = false
                WakeVerdict(id, won = true)
            },
            converse = { throw AssertionError("stole audio") },
        )
        backgroundScope.launch { loop.run() }
        advanceTimeBy(5_000)
        assertEquals(0, recordings)
        free = true
        advanceTimeBy(10_000)
        assertEquals(1, recordings)
    }

    @Test
    fun invalidConfidenceAndRepeatedErrorsBackOffThenStop() = runTest {
        val attempts = mutableListOf<Long>()
        val loop = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = {
                attempts += currentTime
                when (attempts.size) {
                    1 -> hit.copy(confidence = Float.NaN)
                    2 -> hit.copy(confidence = -1f)
                    3 -> hit.copy(confidence = 1.01f)
                    else -> error("recorder unavailable")
                }
            },
            verify = { _, _, _ -> throw AssertionError("invalid detection verified") },
            converse = { throw AssertionError("invalid detection won") },
        )
        val error = runCatching { loop.run() }.exceptionOrNull()
        assertEquals("recorder unavailable", error?.message)
        assertEquals(listOf(0L, 1_000L, 3_000L, 7_000L, 15_000L, 31_000L), attempts)
    }

    @Test
    fun manualAssistWaitsForReleaseAndSuppressesListeningUntilClosed() = runTest {
        val mic = VoiceMicrophone()
        val events = mutableListOf<String>()
        backgroundScope.launch {
            mic.listen {
                events += "listen"
                try {
                    awaitCancellation()
                } finally {
                    withContext(NonCancellable) { delay(100) }
                    events += "released"
                }
            }
        }
        runCurrent()
        val manual = launch {
            mic.manual {
                events += "manual"
                awaitCancellation()
            }
        }
        advanceTimeBy(100)
        assertEquals(listOf("listen"), events)
        advanceTimeBy(5_000)
        assertEquals(listOf("listen", "released", "manual"), events)
        manual.cancelAndJoin()
        runCurrent()
        assertEquals("listen", events.last())
    }

    @Test
    fun manualAssistDoesNotWaitForOrHonorAnOutstandingVerification() = runTest {
        val mic = VoiceMicrophone()
        val loop = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { detection(it) },
            verify = { id, _, _ ->
                withContext(NonCancellable) { delay(1_500) }
                WakeVerdict(id, won = true)
            },
            converse = { throw AssertionError("stale verification honored") },
        )
        backgroundScope.launch { mic.listen { loop.run() } }
        runCurrent()
        mic.manual { assertEquals(0L, currentTime) }
        advanceTimeBy(1_900)
    }

    @Test
    fun winningRoomChimesPublishesAndClosesOnRemoteEnd() = runTest {
        val room = VoiceSessionServiceTest.FakeLiveKitSession(connectEvent = LiveKitEvent.Connected)
        val io = StandardTestDispatcher(testScheduler)
        val call = launch { runWakeConversation(backgroundScope, grant, room, io) { null } }
        runCurrent()
        assertEquals(listOf("chime", "chime-complete", "buffer-start", "connect", "mic", "buffer-end"), room.callOrder)
        assertFalse(room.closed)
        room.events.emit(LiveKitEvent.Disconnected("done", graceful = true))
        call.join()
        assertTrue(room.closed)
        assertEquals(0L, currentTime)
    }

    @Test
    fun manualStartClosesTheWinningRoomBeforeTakingTheMicrophone() = runTest {
        val mic = VoiceMicrophone()
        val room = VoiceSessionServiceTest.FakeLiveKitSession(connectEvent = LiveKitEvent.Connected)
        val io = StandardTestDispatcher(testScheduler)
        var listens = 0
        backgroundScope.launch {
            mic.listen {
                if (++listens == 1) {
                    runWakeConversation(backgroundScope, grant, room, io) { null }
                }
                awaitCancellation()
            }
        }
        runCurrent()
        assertTrue(room.microphoneEnabled.value)
        mic.manual {
            assertTrue(room.closed)
            assertEquals(1, listens)
        }
        runCurrent()
        assertEquals(2, listens)
    }

    @Test
    fun tokenFailureAndAnAbandonedLiveRoomBothReleaseCapture() = runTest {
        val io = StandardTestDispatcher(testScheduler)
        val denied = object : TokenEndpoint {
            override fun fetch(context: CallContext?) = error("denied")
        }
        val failed = VoiceSessionServiceTest.FakeLiveKitSession()
        runWakeConversation(backgroundScope, denied, failed, io) { null }
        assertTrue(failed.closed)
        assertNull(failed.connection)
        assertEquals(0L, currentTime)

        val abandoned = VoiceSessionServiceTest.FakeLiveKitSession(connectEvent = LiveKitEvent.Connected)
        runWakeConversation(backgroundScope, grant, abandoned, io) { null }
        assertTrue(abandoned.closed)
        assertEquals(15 * 60_000L, currentTime)
    }

    @Test
    fun cancelDuringConnectReleasesTheRoomAndCannotPublishLater() = runTest {
        val gate = CompletableDeferred<Unit>()
        val room = VoiceSessionServiceTest.FakeLiveKitSession(connectGate = gate)
        val io = StandardTestDispatcher(testScheduler)
        val call = launch { runWakeConversation(backgroundScope, grant, room, io) { null } }
        runCurrent()
        assertTrue("connect" in room.callOrder)
        call.cancelAndJoin()
        gate.complete(Unit)
        runCurrent()
        assertTrue(room.closed)
        assertFalse(room.microphoneEnabled.value)
    }

    @Test
    fun failedCueCannotPublishAndStalledConnectionTimesOut() = runTest {
        val io = StandardTestDispatcher(testScheduler)
        val silent = VoiceSessionServiceTest.FakeLiveKitSession(chimeFailure = IllegalStateException("no cue"))
        runWakeConversation(backgroundScope, grant, silent, io) { null }
        assertTrue(silent.closed)
        assertEquals(listOf("chime"), silent.callOrder)
        assertEquals(0L, currentTime)

        val stalled = VoiceSessionServiceTest.FakeLiveKitSession(connectGate = CompletableDeferred())
        runWakeConversation(backgroundScope, grant, stalled, io) { null }
        assertTrue(stalled.closed)
        assertFalse(stalled.microphoneEnabled.value)
        assertEquals(20_000L, currentTime)
    }
}

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class WakeListenerServiceTest {
    private lateinit var application: Application

    @Before
    fun setup() {
        application = ApplicationProvider.getApplicationContext()
        AppSettings(application).saveDeviceToken("a".repeat(64))
        Shadows.shadowOf(application).grantPermissions(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
    }

    @Test
    fun startRequiresForegroundSettingsAndExistingMicPermission() {
        WakeListenerService.start(application)
        assertNull(Shadows.shadowOf(application).peekNextStartedService())
        val activity = Robolectric.buildActivity(ComponentActivity::class.java).create()
        WakeListenerService.start(activity.get())
        assertNull(Shadows.shadowOf(application).peekNextStartedService())
        activity.start().resume()
        Shadows.shadowOf(application).denyPermissions(Manifest.permission.RECORD_AUDIO)
        WakeListenerService.start(activity.get())
        assertNull(Shadows.shadowOf(application).peekNextStartedService())
        Shadows.shadowOf(application).grantPermissions(Manifest.permission.RECORD_AUDIO)
        WakeListenerService.start(activity.get())
        assertEquals(
            WakeListenerService::class.java.name,
            Shadows.shadowOf(application).peekNextStartedService()?.component?.className,
        )
        activity.pause().stop().destroy()
    }

    @Test
    fun nullOrStaleNotificationCommandsNeverStartListening() {
        val service = Robolectric.buildService(FakeListener::class.java).create().get()
        assertEquals(Service.START_NOT_STICKY, service.onStartCommand(null, 0, 1))
        service.onStartCommand(Intent("gg.savecraft.mentat.wake.END"), 0, 2)
        assertFalse(WakeListenerService.running.value)
        assertEquals(0, service.starts)
        service.onDestroy()
    }

    @Test
    fun silentOngoingNotificationControlsOnlyTheCurrentCallAndListener() {
        val activity = Robolectric.buildActivity(ComponentActivity::class.java).setup()
        WakeListenerService.start(activity.get())
        val intent = checkNotNull(Shadows.shadowOf(application).peekNextStartedService())
        val service = Robolectric.buildService(FakeListener::class.java).create().get()
        val shadow = Shadows.shadowOf(service)
        try {
            assertEquals(Service.START_NOT_STICKY, service.onStartCommand(intent, 0, 1))
            service.onStartCommand(intent, 0, 2)
            Shadows.shadowOf(Looper.getMainLooper()).idle()
            assertEquals(1, service.starts)
            assertTrue(WakeListenerService.running.value)
            val idle = shadow.lastForegroundNotification
            assertTrue(idle.flags and Notification.FLAG_ONGOING_EVENT != 0)
            val manager = service.getSystemService(NotificationManager::class.java)
            val channel = checkNotNull(manager.getNotificationChannel(idle.channelId))
            assertNull(channel.sound)
            assertFalse(channel.shouldVibrate())
            assertEquals("Stop listening", idle.actions.single().title.toString())
            val stop = Shadows.shadowOf(idle.actions.single().actionIntent).savedIntent

            service.won.complete(Unit)
            Shadows.shadowOf(Looper.getMainLooper()).idle()
            val call = shadow.lastForegroundNotification
            assertEquals(listOf("End session", "Stop listening"), call.actions.map { it.title.toString() })
            val end = Shadows.shadowOf(call.actions.first().actionIntent).savedIntent
            service.onStartCommand(Intent(end).setIdentifier("old"), 0, 3)
            assertFalse(service.closed)
            service.onStartCommand(end, 0, 4)
            Shadows.shadowOf(Looper.getMainLooper()).idle()
            assertTrue(service.closed)
            assertTrue(WakeListenerService.running.value)
            assertEquals(1, shadow.lastForegroundNotification.actions.size)
            service.onStartCommand(stop, 0, 5)
            assertFalse(WakeListenerService.running.value)
            assertTrue(shadow.isForegroundStopped)
        } finally {
            service.onDestroy()
            activity.pause().stop().destroy()
        }
    }

    class FakeListener : WakeListenerService() {
        val won = CompletableDeferred<Unit>()
        var starts = 0
        var closed = false

        override suspend fun listen() {
            starts++
            won.await()
            converse("wake-id", object : TokenEndpoint {
                override fun fetch(context: CallContext?) = error("no network")
            })
            awaitCancellation()
        }

        override suspend fun startConversation(endpoint: TokenEndpoint) {
            try {
                awaitCancellation()
            } finally {
                closed = true
            }
        }
    }
}
