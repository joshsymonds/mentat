package gg.savecraft.mentat.session

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import gg.savecraft.mentat.core.LocalTimers
import gg.savecraft.mentat.core.TimerAlarms
import java.time.Instant
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

internal fun localTimers(context: Context) = LocalTimers(
    context.noBackupFilesDir,
    AndroidTimerAlarms(context.applicationContext),
    SystemClock::elapsedRealtime,
    Instant::now,
    { Settings.Global.getInt(context.contentResolver, Settings.Global.BOOT_COUNT) },
)

private class AndroidTimerAlarms(private val context: Context) : TimerAlarms {
    private val manager get() = context.getSystemService(AlarmManager::class.java)

    // The identifier participates in PendingIntent identity. No user data or
    // command-supplied action, component, extras or URI reaches the receiver.
    private fun pending(token: String, flags: Int) = PendingIntent.getBroadcast(
        context, 0, Intent(context, TimerReceiver::class.java).setIdentifier(token),
        PendingIntent.FLAG_IMMUTABLE or flags,
    )

    override fun schedule(token: String, at: Long) {
        val alarms = manager
        if (!alarms.canScheduleExactAlarms()) throw SecurityException()
        val audio = context.getSystemService(AudioManager::class.java)
        if (audio.getStreamVolume(AudioManager.STREAM_ALARM) == 0) throw TimerAlarms.Muted()
        alarms.setExactAndAllowWhileIdle(
            AlarmManager.ELAPSED_REALTIME_WAKEUP, at, requireNotNull(pending(token, 0)),
        )
    }

    override fun cancel(token: String) {
        val operation = pending(token, PendingIntent.FLAG_NO_CREATE) ?: return
        manager.cancel(operation)
        operation.cancel()
    }
}

class TimerReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val pending = goAsync()
        val wake = context.getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Mentat:Timer")
        try {
            wake.acquire(8_000L)
        } catch (_: RuntimeException) {
            Log.w(TAG, "Could not keep device awake for timer")
        }
        CoroutineScope(Dispatchers.IO).launch {
            try {
                deliver(context, intent) {
                    // A bounded alarm tone works offline and respects system alarm volume.
                    val tone = ToneGenerator(AudioManager.STREAM_ALARM, 100)
                    try {
                        check(tone.startTone(ToneGenerator.TONE_SUP_RINGTONE, 5000))
                        delay(5000)
                    } finally {
                        tone.release()
                    }
                }
            } catch (_: Exception) {
                Log.e(TAG, "Could not sound local timer")
            } finally {
                try {
                    if (wake.isHeld) wake.release()
                } finally {
                    pending.finish()
                }
            }
        }
    }

    internal inline fun deliver(context: Context, intent: Intent, ring: () -> Unit) {
        val token = intent.identifier ?: return
        if (localTimers(context).consume(token)) ring()
    }

    private companion object {
        const val TAG = "MentatTimer"
    }
}
