package gg.savecraft.mentat.session

import android.Manifest
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.IBinder
import android.util.Log
import gg.savecraft.mentat.R
import gg.savecraft.mentat.core.CommandExecutor
import gg.savecraft.mentat.core.CommandStream
import gg.savecraft.mentat.core.HttpCommandStream
import gg.savecraft.mentat.core.PhoneCommand
import gg.savecraft.mentat.core.PhoneLocation
import gg.savecraft.mentat.core.PhoneResult
import gg.savecraft.mentat.core.SystemClock
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch

open class PhoneCommandService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private lateinit var endpoint: AppSettings.Endpoint
    private var stream: CommandStream? = null
    private var streamJob: Job? = null
    private lateinit var executor: CommandExecutor
    private var started = false

    override fun onCreate() {
        super.onCreate()
        executor = commandExecutor()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!started) {
            started = true
            try {
                startForegroundNotification()
            } catch (exception: Exception) {
                Log.e(TAG, "Unable to start phone command service", exception)
                stopSelf()
                return START_NOT_STICKY
            }
            serviceScope.launch {
                AppSettings.changes.collect { revision -> connect(revision) }
            }
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun connect(revision: Long) {
        streamJob?.cancel()
        stream?.close()
        endpoint = AppSettings(this).endpoint ?: return
        val registered = endpoint.deviceToken != null
        val connection = commandStream()
        stream = connection
        streamJob = serviceScope.launch {
            try {
                connection.run { command ->
                    if (revision != AppSettings.changes.value) {
                        throw CancellationException("Phone settings changed")
                    }
                    // The lock can change between any two commands on this stream.
                    if (!registered && command is PhoneCommand.ManageTimer) {
                        PhoneResult(command.id, "error", "enrollment required")
                    } else if (registered && command !== PhoneCommand.Ping && !deviceUnlocked()) {
                        PhoneResult(requireNotNull(command.id), "error", "device locked")
                    } else {
                        executor.execute(command)
                    }
                }
            } catch (exception: CancellationException) {
                throw exception
            } catch (_: Exception) {
                Log.e(TAG, "Phone command stream stopped")
            }
        }
    }

    private fun deviceUnlocked(): Boolean = try {
        getSystemService(KeyguardManager::class.java)?.isDeviceLocked == false
    } catch (_: Exception) {
        false
    }

    override fun onDestroy() {
        try {
            stream?.close()
        } finally {
            serviceScope.cancel()
            super.onDestroy()
        }
    }

    protected open fun commandStream(): CommandStream =
        HttpCommandStream(endpoint.baseUrl, deviceToken = endpoint.deviceToken)

    protected open fun commandExecutor(): CommandExecutor =
        CommandExecutor(
            smsSender = AndroidSmsSender(this, SystemClock),
            contactResolver = AndroidContactResolver(this),
            intentLauncher = AndroidIntentLauncher(this),
            messageStore = AndroidMessageStore(this),
            clock = SystemClock,
            phoneLocation = PhoneLocation(this),
            timers = localTimers(this),
        )

    protected open fun startForegroundNotification() {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(
                NOTIFICATION_CHANNEL_ID,
                getString(R.string.phone_notification_channel),
                NotificationManager.IMPORTANCE_LOW,
            ),
        )
        val notification: Notification = Notification.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle(getString(R.string.phone_notification_title))
            .setContentText(getString(R.string.phone_notification_text))
            .setOngoing(true)
            .build()
        startForeground(NOTIFICATION_ID, notification, foregroundServiceType())
    }

    protected open fun foregroundServiceType(): Int {
        val locationGranted = checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED ||
            checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED
        return ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE or
            if (locationGranted) ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION else 0
    }

    private companion object {
        const val TAG = "MentatPhone"
        const val NOTIFICATION_CHANNEL_ID = "phone-bridge"
        const val NOTIFICATION_ID = 2
    }
}
