package gg.savecraft.mentat.session

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED && intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        // Only the active assistant or a user interaction may resume the microphone.
        WakeRecovery.offer(context)
        if (intent.action == Intent.ACTION_BOOT_COMPLETED || AppSettings(context).deviceToken != null) {
            try {
                context.startForegroundService(Intent(context, PhoneCommandService::class.java))
            } catch (_: RuntimeException) {
                Log.w("MentatPhone", "Command channel will resume when Mentat opens")
            }
        }
    }
}
