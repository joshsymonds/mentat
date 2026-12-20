package gg.savecraft.mentat.session

import android.Manifest
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.ContextWrapper
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleOwner
import gg.savecraft.mentat.MentatAssistant
import gg.savecraft.mentat.core.CallContext
import gg.savecraft.mentat.core.HttpTokenEndpoint
import gg.savecraft.mentat.core.SessionState
import gg.savecraft.mentat.core.TokenEndpoint
import gg.savecraft.mentat.core.WakeClient
import gg.savecraft.mentat.core.WakeVerdict
import gg.savecraft.mentat.wake.HeyGoogleDetector
import java.net.URI
import java.util.UUID
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull

open class WakeListenerService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var listener: Job? = null
    private var conversation: Job? = null
    private var conversationId: String? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            START, RESTORE -> {
                // Re-check at delivery. Stop, enrollment changes or a role switch
                // can happen between scheduling recovery and receiving it.
                if (listener == null && AppSettings(this).listeningEnabled &&
                    (intent.action == START || MentatAssistant.selected(this))) begin()
            }
            STOP -> {
                try {
                    disable(this)
                } finally {
                    shutdown()
                }
            }
            END -> if (conversationId == intent.identifier) conversation?.cancel()
        }
        // A stale action must never start listening or leave an idle service.
        if (listener == null) stopSelf(startId)
        return START_NOT_STICKY
    }

    private fun begin() {
        try {
            val manager = getSystemService(NotificationManager::class.java)
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL, "Wake listening", NotificationManager.IMPORTANCE_LOW).apply {
                    setSound(null, null)
                    enableVibration(false)
                },
            )
            val channel = checkNotNull(manager.getNotificationChannel(CHANNEL))
            check(channel.importance != NotificationManager.IMPORTANCE_NONE)
            check(permitted(this))
            showNotification()
        } catch (_: Exception) {
            Log.w(TAG, "Wake listening requires a microphone and visible foreground controls")
            WakeRecovery.offer(this)
            return
        }
        WakeRecovery.cancel(this)
        mutableRunning.value = true
        listener = serviceScope.launch {
            try {
                listen()
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: LinkageError) {
                Log.w(TAG, "Wake engine unavailable for this phone")
            } catch (_: Exception) {
                Log.w(TAG, "Unable to continue wake listening")
            } finally {
                if (isActive) {
                    shutdown()
                    WakeRecovery.offer(this@WakeListenerService)
                }
            }
        }
    }

    protected open suspend fun listen() {
        val settings = AppSettings(this)
        val revision = AppSettings.changes.value
        val endpoint = checkNotNull(settings.endpoint)
        val base = endpoint.baseUrl
        val token = checkNotNull(endpoint.deviceToken)
        require(validWakeSettings(base, token))
        val client = WakeClient(base, token)
        val audio = WakeAudio(this)
        fun configured() = AppSettings.changes.value == revision
        val loop = WakeListener(
            serviceScope = serviceScope,
            available = {
                if (!configured()) throw SecurityException("Wake settings changed")
                audio.available()
            },
            detect = { audio.detect(it, ::configured) },
            verify = { id, hit, pcm ->
                val request = currentCoroutineContext()
                runInterruptible(Dispatchers.IO) {
                    client.verify(id, hit.confidence, hit.active, hit.headset, pcm, hit.quality) {
                        request.isActive && configured()
                    }
                }
            },
            converse = { id -> converse(id, HttpTokenEndpoint(base, deviceToken = token, wakeId = id)) },
        )
        val settingsWatch = serviceScope.launch {
            AppSettings.changes.first { it != revision }
            shutdown()
        }
        try {
            voiceMicrophone.listen {
                whileAwake { loop.run() }
            }
        } finally {
            settingsWatch.cancel()
            audio.close()
        }
    }

    private suspend fun whileAwake(block: suspend () -> Unit) = coroutineScope {
        val lock = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Mentat:WakeListener")
        lock.setReferenceCounted(false)
        lock.acquire(10 * 60_000L)
        val renewal = launch {
            while (true) {
                delay(9 * 60_000L)
                lock.acquire(10 * 60_000L)
            }
        }
        try {
            block()
        } finally {
            renewal.cancel()
            if (lock.isHeld) lock.release()
        }
    }

    protected suspend fun converse(id: String, endpoint: TokenEndpoint) = coroutineScope {
        conversationId = id
        try {
            showNotification(id)
            val call = launch { startConversation(endpoint) }
            conversation = call
            call.join()
        } finally {
            conversation = null
            conversationId = null
            if (serviceScope.isActive) showNotification()
        }
    }

    protected open suspend fun startConversation(endpoint: TokenEndpoint) {
        runWakeConversation(serviceScope, endpoint, AndroidLiveKitSession(this)) { voiceCallContext() }
    }

    private fun showNotification(id: String? = null) {
        val stop = control(STOP)
        val builder = Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle(if (id == null) "Mentat wake listener" else "Mentat voice session")
            .setContentText(if (id == null) "Listening for the wake phrase" else "End to resume wake listening")
            .setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
            .setOnlyAlertOnce(true)
            .setOngoing(true)
            .setDeleteIntent(stop)
        if (id != null) {
            builder.addAction(Notification.Action.Builder(null, "End session", control(END, id)).build())
        }
        builder.addAction(Notification.Action.Builder(null, "Stop listening", stop).build())
        startForeground(NOTIFICATION_ID, builder.build(), ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
    }

    private fun control(action: String, id: String? = null): PendingIntent =
        PendingIntent.getService(
            this, 0, Intent(this, WakeListenerService::class.java).setAction(action).setIdentifier(id),
            PendingIntent.FLAG_IMMUTABLE,
        )

    private fun shutdown() {
        mutableRunning.value = false
        serviceScope.cancel()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        mutableRunning.value = false
        serviceScope.cancel()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "MentatWake"
        private const val CHANNEL = "wake-listener"
        private const val NOTIFICATION_ID = 3
        private const val RESTORE = "gg.savecraft.mentat.wake.RESTORE"
        private const val START = "gg.savecraft.mentat.wake.START"
        private const val STOP = "gg.savecraft.mentat.wake.STOP"
        private const val END = "gg.savecraft.mentat.wake.END"
        private val mutableRunning = MutableStateFlow(false)
        val running: StateFlow<Boolean> = mutableRunning.asStateFlow()

        /** Opt in only from the visible settings screen. */
        fun start(context: Context): Boolean {
            var owner = context
            while (owner is ContextWrapper && owner !is LifecycleOwner) owner = owner.baseContext
            if (owner !is LifecycleOwner || !owner.lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) return false
            if (context.getSystemService(KeyguardManager::class.java).isDeviceLocked || !permitted(context)) return false
            val settings = AppSettings(context)
            if (settings.deviceToken == null) return false
            settings.setListeningEnabled(true)
            return request(context, START)
        }

        /** The OS rebinds its selected assistant after updates, boot and process loss. */
        internal fun restore(context: Context) {
            if (!MentatAssistant.selected(context) || running.value || !AppSettings(context).listeningEnabled) return
            if (!permitted(context) || !request(context, RESTORE)) WakeRecovery.offer(context)
        }

        private fun permitted(context: Context) =
            context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
                context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED &&
                context.getSystemService(NotificationManager::class.java).areNotificationsEnabled()

        private fun request(context: Context, action: String): Boolean = try {
            context.startForegroundService(Intent(context, WakeListenerService::class.java).setAction(action)) != null
        } catch (_: RuntimeException) {
            Log.w(TAG, "Unable to start wake listening")
            false
        }

        private fun disable(context: Context) {
            try {
                AppSettings(context).setListeningEnabled(false)
            } finally {
                WakeRecovery.cancel(context)
            }
        }

        fun stop(context: Context) {
            try {
                disable(context)
            } finally {
                suspendListening(context)
            }
        }

        internal fun suspendListening(context: Context) {
            context.stopService(Intent(context, WakeListenerService::class.java))
        }
    }
}

internal fun validWakeSettings(base: String, token: String): Boolean =
    token.matches(Regex("[0-9a-f]{64}")) && runCatching {
        val uri = URI(base)
        uri.scheme.equals("https", ignoreCase = true) && uri.host != null && uri.userInfo == null &&
            uri.query == null && uri.fragment == null
    }.getOrDefault(false)

internal data class WakeDetection(
    val confidence: Float,
    val active: Boolean,
    val headset: Boolean,
    val quality: Int? = null,
)

internal class WakeListener(
    private val serviceScope: CoroutineScope,
    private val available: () -> Boolean,
    private val detect: suspend (WakeClip) -> WakeDetection?,
    private val verify: suspend (String, WakeDetection, ByteArray) -> WakeVerdict?,
    private val converse: suspend (String) -> Unit,
) {
    private var pendingVerification: Job? = null

    suspend fun run() {
        var failures = 0
        while (true) {
            currentCoroutineContext().ensureActive()
            try {
                if (pendingVerification?.isCompleted == false || !available()) {
                    delay(1_000)
                    continue
                }
                val verdict = detectAndVerify()
                if (verdict == null) {
                    // Capture was interrupted or incomplete.
                    delay(1_000)
                    continue
                }
                currentCoroutineContext().ensureActive()
                if (verdict.won && available()) {
                    converse(verdict.id)
                }
                failures = 0
                delay(3_000)
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (denied: SecurityException) {
                throw denied
            } catch (failure: Exception) {
                if (++failures >= 6) throw failure
                delay(1_000L shl (failures - 1))
            }
        }
    }

    private suspend fun detectAndVerify(): WakeVerdict? {
        val clip = WakeClip()
        try {
            val detection = detect(clip) ?: return null
            currentCoroutineContext().ensureActive()
            require(detection.confidence in 0f..1f)
            val id = UUID.randomUUID().toString()
            val pcm = clip.takePcm() ?: return null
            // Manual takeover must never wait for a blocking socket. The request
            // owns the PCM until it exits, including cancellation before dispatch.
            val request = serviceScope.async { verify(id, detection, pcm) }
            request.invokeOnCompletion { pcm.fill(0) }
            pendingVerification = request
            try {
                return withTimeoutOrNull(3_000) { request.await() } ?: WakeVerdict(id, false)
            } finally {
                request.cancel()
            }
        } finally {
            clip.clear()
        }
    }
}

internal suspend fun runWakeConversation(
    serviceScope: CoroutineScope,
    endpoint: TokenEndpoint,
    room: LiveKitSession,
    tokenDispatcher: CoroutineDispatcher = Dispatchers.IO,
    context: () -> CallContext?,
): Unit = coroutineScope {
    val controller = VoiceSessionController(
        tokenEndpoint = endpoint,
        liveKitSession = room,
        stopService = {}, // Remote end closes just this room.
        scope = this,
        callContext = context,
        tokenDispatcher = tokenDispatcher,
        requireChime = true,
    )
    // Token fetch is blocking. Close the room on cancellation even if the
    // fetch hasn't returned yet. Its cancelled continuation cannot connect.
    val startup = serviceScope.launch { controller.start() }
    try {
        val initial = withTimeoutOrNull(20_000) {
            controller.state.first {
                it == SessionState.Live || it == SessionState.Ended || it is SessionState.Failed
            }
        }
        if (initial == SessionState.Live) {
            withTimeoutOrNull(15 * 60_000L) {
                controller.state.first { it == SessionState.Ended || it is SessionState.Failed }
            }
        }
    } finally {
        startup.cancel()
        controller.close()
    }
}

internal class WakeAudio(private val context: Context) : AutoCloseable {
    private val audio = context.getSystemService(AudioManager::class.java)
    private val power = context.getSystemService(PowerManager::class.java)
    private val keyguard = context.getSystemService(KeyguardManager::class.java)
    private val detector = lazy { HeyGoogleDetector(context) }

    // No audio focus, route changes, or attempts to displace other recorders.
    fun available(recording: Boolean = false): Boolean =
        microphoneAvailable(recording) && !hasAudibleMedia()

    private fun microphoneAvailable(recording: Boolean): Boolean =
        audio.mode == AudioManager.MODE_NORMAL && !audio.isMicrophoneMute &&
            audio.activeRecordingConfigurations.size <= (if (recording) 1 else 0)

    private fun hasAudibleMedia(): Boolean {
        if (!audio.isMusicActive || audio.isStreamMute(AudioManager.STREAM_MUSIC) ||
            audio.getStreamVolume(AudioManager.STREAM_MUSIC) == 0
        ) return false

        // Muted autoplay still drives isMusicActive. Android omits client-muted
        // players from the public list. Ignore unrelated sounds such as alerts.
        return audio.activePlaybackConfigurations.any {
            it.audioAttributes.volumeControlStream == AudioManager.STREAM_MUSIC
        }
    }

    suspend fun detect(clip: WakeClip, configured: () -> Boolean): WakeDetection? = withContext(Dispatchers.IO) {
        val model = detector.value
        model.reset()
        currentCoroutineContext().ensureActive()
        if (!available()) return@withContext null
        val minimum = AudioRecord.getMinBufferSize(RATE, MONO, PCM)
        check(minimum > 0)
        if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            throw SecurityException("Microphone permission lost")
        }
        val recorder = AudioRecord(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            RATE, MONO, PCM, maxOf(minimum, FRAME * Short.SIZE_BYTES * 4),
        )
        try {
            check(recorder.state == AudioRecord.STATE_INITIALIZED)
            recorder.startRecording()
            check(recorder.recordingState == AudioRecord.RECORDSTATE_RECORDING)
            var quality = WakeQuality()
            val confidence = readWakeFrames(
                clip = clip,
                read = { frame, limit -> recorder.read(frame, 0, limit, AudioRecord.READ_NON_BLOCKING) },
                process = { samples, count ->
                    quality.add(samples, count)
                    model.process(samples, count)
                },
                available = {
                    configured() && microphoneAvailable(recording = true) &&
                        recorder.activeRecordingConfiguration?.isClientSilenced != true
                },
                mediaActive = ::hasAudibleMedia,
                resetDetector = {
                    model.reset()
                    quality = WakeQuality()
                },
            ) ?: return@withContext null
            // No permission to read global app usage. Use the current display
            // and keyguard state, and actual routes rather than paired devices.
            val active = power.isInteractive && !keyguard.isKeyguardLocked && !keyguard.isDeviceLocked
            val headset = isHeadset(recorder.routedDevice?.type) ||
                audio.getAudioDevicesForAttributes(ASSISTANT).any { isHeadset(it.type) }
            WakeDetection(confidence, active, headset, quality.score())
        } finally {
            try {
                recorder.release()
            } finally {
                model.reset()
            }
        }
    }

    override fun close() {
        if (detector.isInitialized()) detector.value.close()
    }

    private companion object {
        const val RATE = 16_000
        const val MONO = AudioFormat.CHANNEL_IN_MONO
        const val PCM = AudioFormat.ENCODING_PCM_16BIT
        val ASSISTANT = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ASSISTANT).build()
    }
}

internal fun isHeadset(type: Int?) = when (type) {
    AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
    AudioDeviceInfo.TYPE_USB_HEADSET, AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
    AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, AudioDeviceInfo.TYPE_BLE_HEADSET,
    AudioDeviceInfo.TYPE_HEARING_AID -> true
    else -> false
}

private const val FRAME = 1_280 // up to 80 ms at 16 kHz
private const val STALL_MILLIS = 2_000L
private const val TAIL_TIMEOUT_MILLIS = 500L
private const val MEDIA_SETTLE_MILLIS = 300L

internal suspend fun readWakeFrames(
    read: (ShortArray, Int) -> Int,
    process: (ShortArray, Int) -> Float?,
    available: () -> Boolean,
    clip: WakeClip,
    now: () -> Long = SystemClock::elapsedRealtime,
    mediaActive: () -> Boolean = { false },
    resetDetector: () -> Unit = {},
): Float? {
    val frame = ShortArray(FRAME)
    var complete = false
    var lastData = now()
    var nextCheck = lastData
    var confirmingMedia = false
    try {
        while (true) {
            currentCoroutineContext().ensureActive()
            val time = now()
            if (time >= nextCheck) {
                if (!available()) return null
                // Playback can start before Android reports the player's mute.
                // Drain and discard PCM until a second check confirms playback.
                if (mediaActive()) {
                    if (confirmingMedia) return null
                    confirmingMedia = true
                    clip.clear()
                    resetDetector()
                    nextCheck = time + MEDIA_SETTLE_MILLIS
                } else {
                    confirmingMedia = false
                    nextCheck = time + 250
                }
            }
            val count = read(frame, frame.size)
            check(count in 0..frame.size)
            if (count == 0) {
                check(time - lastData < STALL_MILLIS)
                delay(20)
                continue
            }
            // Empty non-blocking reads are normal. Discard history across a stall
            // even if the first read on resuming already has data.
            if (time - lastData >= STALL_MILLIS) clip.clear()
            lastData = time
            if (confirmingMedia) continue
            clip.add(frame, count)
            val confidence = process(frame, count) ?: continue

            // Read only the next 100 ms on this recorder. Bound the whole tail
            // from the triggering read, even if data trickles in or we resume late.
            val deadline = lastData + TAIL_TIMEOUT_MILLIS
            while (clip.remainingTail > 0) {
                currentCoroutineContext().ensureActive()
                if (!available() || mediaActive() || now() >= deadline) return null
                val limit = minOf(frame.size, clip.remainingTail)
                val received = read(frame, limit)
                if (received !in 0..limit) return null
                if (received == 0) delay(20) else clip.addTail(frame, received)
            }
            currentCoroutineContext().ensureActive()
            if (!available() || mediaActive() || now() >= deadline) return null
            complete = true
            return confidence
        }
    } finally {
        frame.fill(0)
        if (!complete) clip.clear()
    }
}
