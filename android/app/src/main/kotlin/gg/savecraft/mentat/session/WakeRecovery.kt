package gg.savecraft.mentat.session

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import gg.savecraft.mentat.DeviceSetupActivity

/** A visible recovery path if Android did not rebind the assistant or denied a start. */
internal object WakeRecovery {
    const val RESUME = "gg.savecraft.mentat.wake.RESUME"
    private const val ID = 4
    private const val CHANNEL = "wake-recovery"

    fun cancel(context: Context) = context.getSystemService(NotificationManager::class.java).cancel(ID)

    fun offer(context: Context) {
        if (WakeListenerService.running.value || !AppSettings(context).listeningEnabled ||
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        val manager = context.getSystemService(NotificationManager::class.java)
        if (!manager.areNotificationsEnabled()) return
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, "Resume wake listening", NotificationManager.IMPORTANCE_LOW),
        )
        val resume = PendingIntent.getActivity(
            context, 0, Intent(context, DeviceSetupActivity::class.java).setAction(RESUME),
            PendingIntent.FLAG_IMMUTABLE,
        )
        manager.notify(
            ID, Notification.Builder(context, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("Mentat listening is paused")
                .setContentText("Tap to resume Hey Google on this phone.")
                .setOnlyAlertOnce(true)
                .setAutoCancel(true)
                .setContentIntent(resume)
                .build(),
        )
    }
}
