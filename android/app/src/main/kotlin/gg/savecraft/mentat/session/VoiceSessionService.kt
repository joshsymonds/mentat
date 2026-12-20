package gg.savecraft.mentat.session

import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.app.UiModeManager
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.os.Binder
import android.os.IBinder
import android.util.Log
import gg.savecraft.mentat.R
import gg.savecraft.mentat.core.CallContext
import gg.savecraft.mentat.core.HttpTokenEndpoint
import gg.savecraft.mentat.core.PhoneLocation
import gg.savecraft.mentat.core.SessionEvent
import gg.savecraft.mentat.core.SessionState
import gg.savecraft.mentat.core.SessionStateMachine
import gg.savecraft.mentat.core.TokenEndpoint
import gg.savecraft.mentat.core.TokenFetchException
import gg.savecraft.mentat.core.TokenGrant
import gg.savecraft.mentat.core.Transcript
import gg.savecraft.mentat.core.TranscriptSegment
import java.time.ZoneId
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

open class VoiceSessionService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val binder = LocalBinder()
    private lateinit var controller: VoiceSessionController
    private var started = false
    private var manualJob: Job? = null
    private var ownsMicrophone = false

    open val state: StateFlow<SessionState>
        get() = controller.state
    val transcript: StateFlow<List<TranscriptSegment>>
        get() = controller.transcript
    val micEnabled: StateFlow<Boolean>
        get() = controller.micEnabled

    override fun onCreate() {
        super.onCreate()
        controller = VoiceSessionController(
            tokenEndpoint = tokenEndpoint(),
            liveKitSession = liveKitSession(),
            stopService = ::stopVoiceService,
            scope = serviceScope,
            callContext = ::callContext,
        )
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!started) {
            started = true
            try {
                startForegroundNotification()
            } catch (exception: Exception) {
                controller.serviceStartFailed(
                    exception.message ?: "Unable to start voice service",
                )
                stopVoiceService()
                return START_NOT_STICKY
            }
            manualJob = serviceScope.launch {
                voiceMicrophone.manual {
                    ownsMicrophone = true
                    try {
                        controller.start()
                        // The room outlives start(). Keep ownership until close.
                        awaitCancellation()
                    } finally {
                        ownsMicrophone = false
                    }
                }
            }
        }
        return START_NOT_STICKY
    }

    override fun onBind(intent: Intent?): IBinder = binder

    override fun onDestroy() {
        try {
            controller.close()
        } finally {
            try {
                serviceScope.cancel()
            } finally {
                super.onDestroy()
            }
        }
    }

    fun mute(muted: Boolean) {
        serviceScope.launch {
            if (ownsMicrophone) controller.mute(muted)
        }
    }

    fun end() {
        serviceScope.launch {
            try {
                controller.end()
            } finally {
                stopForeground(STOP_FOREGROUND_REMOVE)
            }
        }
    }

    protected open fun tokenEndpoint(): TokenEndpoint {
        val settings = AppSettings(this)
        return object : TokenEndpoint {
            override fun fetch(context: CallContext?): TokenGrant {
                val endpoint = settings.endpoint ?: throw TokenFetchException("Re-enroll this phone")
                if (endpoint.deviceToken != null && getSystemService(KeyguardManager::class.java).isDeviceLocked) {
                    throw TokenFetchException("Unlock this phone to start a personal call")
                }
                return HttpTokenEndpoint(endpoint.baseUrl, deviceToken = endpoint.deviceToken).fetch(context)
            }
        }
    }

    protected open fun liveKitSession(): LiveKitSession = AndroidLiveKitSession(this)

    protected open fun callContext(): CallContext = voiceCallContext()

    protected open fun stopVoiceService() {
        manualJob?.cancel()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    protected open fun startForegroundNotification() {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(
                NOTIFICATION_CHANNEL_ID,
                getString(R.string.voice_notification_channel),
                NotificationManager.IMPORTANCE_LOW,
            ),
        )
        val notification: Notification = Notification.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle(getString(R.string.voice_notification_title))
            .setContentText(getString(R.string.voice_notification_text))
            .setOngoing(true)
            .build()
        startForeground(NOTIFICATION_ID, notification)
    }

    inner class LocalBinder : Binder() {
        fun service(): VoiceSessionService = this@VoiceSessionService
    }

    private companion object {
        const val NOTIFICATION_CHANNEL_ID = "voice-session"
        const val NOTIFICATION_ID = 1
    }
}

/** Time zone, a recent fix, and Android Auto's car mode, read without waiting on anything. */
internal fun Context.voiceCallContext() = CallContext(
    timeZone = ZoneId.systemDefault().id,
    location = PhoneLocation(this).recent(),
    driving = getSystemService(UiModeManager::class.java)?.currentModeType ==
        Configuration.UI_MODE_TYPE_CAR,
)

internal class VoiceSessionController(
    private val tokenEndpoint: TokenEndpoint,
    private val liveKitSession: LiveKitSession,
    private val stopService: () -> Unit,
    private val scope: CoroutineScope,
    private val callContext: () -> CallContext? = { null },
    private val tokenDispatcher: CoroutineDispatcher = Dispatchers.IO,
    private val requireChime: Boolean = false,
) {
    private val machine = SessionStateMachine()
    private val transcriptStore = Transcript()
    private val mutableState = MutableStateFlow(machine.state)
    private val mutableTranscript = MutableStateFlow(transcriptStore.segments)
    private val mutableMicEnabled = MutableStateFlow(false)
    private var ending = false
    private var eventJob: Job? = null
    private var transcriptJob: Job? = null

    val state: StateFlow<SessionState> = mutableState.asStateFlow()
    val transcript: StateFlow<List<TranscriptSegment>> = mutableTranscript.asStateFlow()
    val micEnabled: StateFlow<Boolean> = mutableMicEnabled.asStateFlow()

    suspend fun start() {
        eventJob = scope.launch(start = CoroutineStart.UNDISPATCHED) {
            liveKitSession.events.collect(::onLiveKitEvent)
        }
        transcriptJob = scope.launch(start = CoroutineStart.UNDISPATCHED) {
            liveKitSession.transcripts.collect { segment ->
                transcriptStore.update(segment)
                mutableTranscript.value = transcriptStore.segments
            }
        }
        transition(SessionEvent.AssistInvoked)
        try {
            coroutineScope {
                val chimeResult = async(start = CoroutineStart.UNDISPATCHED) {
                    try {
                        liveKitSession.playListeningChime()
                    } catch (exception: CancellationException) {
                        throw exception
                    } catch (exception: Exception) {
                        if (requireChime) throw exception
                        Log.w("MentatAssist", "Unable to play listening chime", exception)
                    }
                }
                val grantResult = async(tokenDispatcher) {
                    try {
                        // the context only colours the greeting; failing to read it never blocks a call
                        val context = try {
                            callContext()
                        } catch (exception: Exception) {
                            Log.w("MentatAssist", "Unable to read call context", exception)
                            null
                        }
                        Result.success(tokenEndpoint.fetch(context))
                    } catch (exception: CancellationException) {
                        throw exception
                    } catch (exception: Exception) {
                        Result.failure(exception)
                    }
                }
                chimeResult.await()
                liveKitSession.withPreconnectAudio {
                    val grant = grantResult.await().getOrElse { exception ->
                        transition(SessionEvent.TokenFailed(exception.message ?: "Unable to fetch voice token"))
                        return@withPreconnectAudio
                    }
                    currentCoroutineContext().ensureActive()
                    transition(SessionEvent.TokenReceived(grant))
                    try {
                        liveKitSession.connect(grant.url, grant.token)
                        currentCoroutineContext().ensureActive()
                        liveKitSession.setMicEnabled(true)
                        mutableMicEnabled.value = true
                    } catch (exception: CancellationException) {
                        throw exception
                    } catch (exception: Exception) {
                        transition(SessionEvent.ConnectFailed(exception.message ?: "Unable to connect to voice session"))
                    }
                }
            }
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            val reason = exception.message ?: "Unable to start audio capture"
            when (state.value) {
                SessionState.FetchingToken -> transition(SessionEvent.TokenFailed(reason))
                is SessionState.Failed -> Unit
                else -> transition(SessionEvent.ConnectFailed(reason))
            }
        }
    }

    fun serviceStartFailed(reason: String) {
        transition(SessionEvent.ServiceStartFailed(reason))
    }

    suspend fun mute(muted: Boolean) {
        val enabled = !muted
        try {
            liveKitSession.setMicEnabled(enabled)
            mutableMicEnabled.value = enabled
        } catch (exception: Exception) {
            Log.w("MentatAssist", "Unable to change microphone state", exception)
        }
    }

    suspend fun end() {
        end(disconnect = true)
    }

    private suspend fun end(disconnect: Boolean) {
        ending = true
        transition(SessionEvent.EndRequested)
        try {
            if (disconnect) {
                liveKitSession.disconnect()
            }
        } finally {
            try {
                close()
            } finally {
                stopService()
            }
        }
    }

    fun close() {
        try {
            eventJob?.cancel()
        } finally {
            try {
                transcriptJob?.cancel()
            } finally {
                liveKitSession.close()
            }
        }
    }

    private suspend fun onLiveKitEvent(event: LiveKitEvent) {
        if (ending) {
            return
        }
        if (event is LiveKitEvent.Disconnected && state.value == SessionState.Connecting) {
            transition(SessionEvent.ConnectFailed(event.reason))
            return
        }
        if (event is LiveKitEvent.Disconnected && event.graceful) {
            end(disconnect = false)
            return
        }
        if (event is LiveKitEvent.Disconnected && state.value == SessionState.Live) {
            transition(SessionEvent.ConnectionLost)
        }
        LiveKitSession.eventFor(event)?.let(::transition)
    }

    private fun transition(event: SessionEvent) {
        mutableState.value = machine.transition(event)
    }
}

/** Both services run in the app process. Give an explicit assist priority over
 * detection, pending verification, and even a conversation started by wake. */
internal class VoiceMicrophone {
    private val exclusive = Mutex()
    private val manualUsers = MutableStateFlow(0)

    suspend fun manual(session: suspend () -> Unit) {
        manualUsers.update { it + 1 }
        try {
            exclusive.withLock { session() }
        } finally {
            manualUsers.update { it - 1 }
        }
    }

    suspend fun listen(listener: suspend () -> Unit) {
        manualUsers.collectLatest { users ->
            // collectLatest cancels the listener. The lock also waits for its
            // finally blocks (including AudioRecord.release on IO) to finish.
            if (users == 0) {
                exclusive.withLock {
                    if (manualUsers.value == 0) listener()
                }
            }
        }
    }
}

internal val voiceMicrophone = VoiceMicrophone()
