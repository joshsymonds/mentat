package gg.savecraft.mentat.session

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.MediaPlayer
import android.util.Log
import gg.savecraft.mentat.R
import gg.savecraft.mentat.core.SessionEvent
import gg.savecraft.mentat.core.TranscriptSegment
import io.livekit.android.AudioOptions
import io.livekit.android.LiveKit
import io.livekit.android.audio.AudioSwitchHandler
import io.livekit.android.LiveKitOverrides
import livekit.org.webrtc.PeerConnectionFactory
import io.livekit.android.events.DisconnectReason
import io.livekit.android.events.RoomEvent
import io.livekit.android.audio.withPreconnectAudio
import io.livekit.android.events.collect
import io.livekit.android.room.Room
import io.livekit.android.room.datastream.StreamException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import kotlin.coroutines.resume

sealed interface LiveKitEvent {
    data object Connected : LiveKitEvent
    data object Reconnecting : LiveKitEvent
    data object Reconnected : LiveKitEvent
    data class Disconnected(val reason: String, val graceful: Boolean) : LiveKitEvent
}

interface LiveKitSession {
    val events: Flow<LiveKitEvent>
    val transcripts: Flow<TranscriptSegment>

    suspend fun withPreconnectAudio(operation: suspend () -> Unit)

    suspend fun playListeningChime()

    suspend fun connect(url: String, token: String)

    suspend fun setMicEnabled(enabled: Boolean)

    suspend fun disconnect()

    fun close()

    companion object {
        fun gracefulDisconnect(reason: DisconnectReason): Boolean =
            reason == DisconnectReason.ROOM_DELETED ||
                reason == DisconnectReason.PARTICIPANT_REMOVED

        fun eventFor(event: LiveKitEvent): SessionEvent? = when (event) {
            LiveKitEvent.Connected -> SessionEvent.RoomConnected
            LiveKitEvent.Reconnecting -> SessionEvent.ConnectionLost
            LiveKitEvent.Reconnected -> SessionEvent.Reconnected
            is LiveKitEvent.Disconnected -> if (event.graceful) {
                SessionEvent.EndRequested
            } else {
                SessionEvent.ReconnectFailed(event.reason)
            }
        }

        fun transcriptSegmentFor(
            streamId: String,
            participantIdentity: String,
            text: String,
            attributes: Map<String, String>,
        ) = TranscriptSegment(
            id = attributes[SEGMENT_ID_ATTRIBUTE] ?: streamId,
            participantIdentity = participantIdentity,
            text = text,
            final = attributes[TRANSCRIPTION_FINAL_ATTRIBUTE] == "true",
        )
    }
}

internal suspend fun streamTranscript(
    chunks: Flow<String>,
    segment: TranscriptSegment,
    isLocalSpeaker: Boolean,
    emit: suspend (TranscriptSegment) -> Unit,
) {
    // Each caller stream replaces the previous recognition snapshot. The agent
    // instead writes deltas into one stream and puts its final flag in the
    // trailer, which LiveKit Android 2.32 doesn't expose.
    val text = StringBuilder()
    chunks.collect { chunk ->
        if (chunk.isNotEmpty()) {
            text.append(chunk)
            emit(segment.copy(text = text.toString(), final = false))
        }
    }
    if (text.isNotEmpty() && (segment.final || !isLocalSpeaker)) {
        emit(segment.copy(text = text.toString(), final = true))
    }
}

internal fun voiceRoomOverrides(context: Context) = LiveKitOverrides(
    // Keep LiveKit's route selection and focus release. Let the music app
    // attenuate temporarily instead of losing focus as for a phone call.
    audioOptions = AudioOptions(
        audioHandler = AudioSwitchHandler(context.applicationContext).apply {
            focusMode = AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK
        },
    ),
    // Android's WebRTC network monitor can pin ICE sockets to physical Wi-Fi
    // and omit the Tailscale tunnel. Let Android route them like signaling.
    peerConnectionFactoryOptions = PeerConnectionFactory.Options().apply {
        disableNetworkMonitor = true
    },
)

class AndroidLiveKitSession(context: Context) : LiveKitSession {
    private val appContext = context.applicationContext
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val room: Room = LiveKit.create(appContext, overrides = voiceRoomOverrides(appContext))
    private val mutableEvents = MutableSharedFlow<LiveKitEvent>(extraBufferCapacity = 8)
    private val mutableTranscripts = MutableSharedFlow<TranscriptSegment>(extraBufferCapacity = 8)
    private var disconnected = false
    private var closed = false

    override val events: Flow<LiveKitEvent> = mutableEvents.asSharedFlow()
    override val transcripts: Flow<TranscriptSegment> = mutableTranscripts.asSharedFlow()

    init {
        scope.launch {
            room.events.collect { event ->
                event.toLiveKitEvent()?.let(mutableEvents::tryEmit)
            }
        }
        val streamOrder = AtomicLong()
        room.registerTextStreamHandler(TRANSCRIPTION_TOPIC) { reader, participantIdentity ->
            val segment = LiveKitSession.transcriptSegmentFor(
                streamId = reader.info.id,
                participantIdentity = participantIdentity.value,
                text = "",
                attributes = reader.info.attributes,
            ).copy(streamOrder = streamOrder.incrementAndGet())
            val localSpeaker = participantIdentity == room.localParticipant.identity
            scope.launch {
                try {
                    streamTranscript(reader.flow, segment, localSpeaker, mutableTranscripts::emit)
                } catch (error: StreamException) {
                    Log.w("LiveKitSession", "Transcript stream ended early", error)
                }
            }
        }
    }


    // RoomOptions.preconnect in 2.32 starts only after joining the room.
    // Capture from the chime while the token and the connection are pending.
    @Suppress("DEPRECATION")
    override suspend fun withPreconnectAudio(operation: suspend () -> Unit) {
        room.withPreconnectAudio(operation = operation)
    }

    override suspend fun playListeningChime() {
        val player = checkNotNull(
            MediaPlayer.create(
                appContext,
                R.raw.listening,
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ASSISTANT)
                    .build(),
                0,
            ),
        ) {
            "Unable to load listening chime"
        }
        val released = AtomicBoolean(false)
        fun releasePlayer() {
            if (released.compareAndSet(false, true)) {
                player.release()
            }
        }
        suspendCancellableCoroutine { continuation ->
            player.setOnCompletionListener {
                releasePlayer()
                continuation.resume(Unit)
            }
            player.setOnErrorListener { _, what, extra ->
                releasePlayer()
                continuation.resumeWith(
                    Result.failure(IllegalStateException("Listening chime playback failed ($what, $extra)")),
                )
                true
            }
            continuation.invokeOnCancellation {
                if (released.compareAndSet(false, true)) {
                    player.setOnCompletionListener(null)
                    player.setOnErrorListener(null)
                    player.release()
                }
            }
            try {
                player.start()
            } catch (exception: Exception) {
                releasePlayer()
                throw exception
            }
        }
    }

    override suspend fun connect(url: String, token: String) {
        room.connect(url, token)
    }

    override suspend fun setMicEnabled(enabled: Boolean) {
        room.localParticipant.setMicrophoneEnabled(enabled)
    }

    override suspend fun disconnect() {
        if (!disconnected) {
            room.disconnect()
            disconnected = true
        }
    }

    override fun close() {
        if (closed) {
            return
        }
        closed = true
        try {
            if (!disconnected) {
                room.disconnect()
                disconnected = true
            }
        } finally {
            try {
                room.release()
            } finally {
                scope.cancel()
            }
        }
    }

    private fun RoomEvent.toLiveKitEvent(): LiveKitEvent? = when (this) {
        is RoomEvent.Connected -> LiveKitEvent.Connected
        is RoomEvent.Reconnecting -> LiveKitEvent.Reconnecting
        is RoomEvent.Reconnected -> LiveKitEvent.Reconnected
        is RoomEvent.FailedToConnect -> LiveKitEvent.Disconnected(
            reason = error.message ?: "Unable to connect to voice session",
            graceful = false,
        )
        is RoomEvent.Disconnected -> {
            disconnected = true
            LiveKitEvent.Disconnected(
                reason = error?.message ?: reason.name,
                graceful = LiveKitSession.gracefulDisconnect(reason),
            )
        }
        else -> null
    }
}

private const val TRANSCRIPTION_TOPIC = "lk.transcription"
private const val TRANSCRIPTION_FINAL_ATTRIBUTE = "lk.transcription_final"
private const val SEGMENT_ID_ATTRIBUTE = "lk.segment_id"
