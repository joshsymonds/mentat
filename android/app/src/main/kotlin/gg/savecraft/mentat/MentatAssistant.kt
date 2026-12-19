package gg.savecraft.mentat

import android.app.KeyguardManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.service.voice.VoiceInteractionService
import android.service.voice.VoiceInteractionSession
import android.service.voice.VoiceInteractionSessionService
import android.speech.RecognitionService
import android.speech.SpeechRecognizer
import gg.savecraft.mentat.session.WakeListenerService

/** Android binds this when Mentat is the selected digital assistant. */
class MentatAssistant : VoiceInteractionService() {
    private var retired = false

    override fun onReady() {
        super.onReady()
        // The framework can deliver an old ready callback after shutdown.
        if (retired || !selected(this)) return
        try {
            setDisabledShowContext(VoiceInteractionSession.SHOW_WITH_ASSIST or VoiceInteractionSession.SHOW_WITH_SCREENSHOT)
        } catch (_: SecurityException) {
            // We lost the role before Android could apply the context restrictions.
            return
        }
        WakeListenerService.restore(this)
    }

    override fun onShutdown() {
        retired = true
        if (!selected(this)) WakeListenerService.suspendListening(this)
        super.onShutdown()
    }

    override fun onDestroy() {
        retired = true
        super.onDestroy()
    }

    companion object {
        fun selected(context: Context): Boolean =
            isActiveService(context, ComponentName(context, MentatAssistant::class.java))
    }
}

class MentatSessionService : VoiceInteractionSessionService() {
    override fun onNewSession(args: Bundle?): VoiceInteractionSession = MentatSession(this)
}

/** Only a system invocation opens a call. Never forward screen content or invocation extras. */
internal class MentatSession(context: Context) : VoiceInteractionSession(context) {
    override fun onPrepareShow(args: Bundle?, showFlags: Int) {
        super.onPrepareShow(args, showFlags)
        setUiEnabled(false)
    }

    override fun onShow(args: Bundle?, showFlags: Int) {
        super.onShow(args, showFlags)
        if (!MentatAssistant.selected(context) || context.getSystemService(KeyguardManager::class.java).isDeviceLocked) {
            finish()
            return
        }
        try {
            startAssistantActivity(
                Intent(context, AssistActivity::class.java)
                    .setAction(Intent.ACTION_ASSIST)
                    .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            )
        } catch (_: RuntimeException) {
            // A stale session can lose the assistant role while being shown.
            finish()
        }
    }
}

// Android requires a recognition component in voice-interaction metadata.
// Mentat handles speech inside its calls and does not offer a dictation API.
class MentatRecognitionService : RecognitionService() {
    override fun onStartListening(recognizerIntent: Intent, listener: Callback) {
        listener.error(SpeechRecognizer.ERROR_CLIENT)
    }
    override fun onCancel(listener: Callback) = Unit
    override fun onStopListening(listener: Callback) = Unit
}
