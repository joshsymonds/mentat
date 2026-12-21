package gg.savecraft.mentat

import android.Manifest
import android.app.AlarmManager
import android.app.KeyguardManager
import android.app.role.RoleManager
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioManager
import android.os.Bundle
import android.provider.Settings
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.core.net.toUri
import gg.savecraft.mentat.session.AppSettings
import gg.savecraft.mentat.session.PhoneCommandService
import gg.savecraft.mentat.session.WakeListenerService
import gg.savecraft.mentat.session.WakeRecovery

/** Private settings screen, also reachable through the recovery notification. */
class DeviceSetupActivity : ComponentActivity() {
    private var selected by mutableStateOf(false)
    private var enabled by mutableStateOf(false)
    private var exactAlarmsAllowed by mutableStateOf(false)
    private var alarmMuted by mutableStateOf(false)
    private val assistantRequest = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        selected = MentatAssistant.selected(this)
        if (selected) status = ""
    }

    private fun chooseAssistant() {
        val roles = getSystemService(RoleManager::class.java)
        try {
            // An upgrade may retain an activity-only role. Android needs a
            // fresh selection in that case, even though the package matches.
            if (roles.isRoleAvailable(RoleManager.ROLE_ASSISTANT) && !roles.isRoleHeld(RoleManager.ROLE_ASSISTANT)) {
                assistantRequest.launch(roles.createRequestRoleIntent(RoleManager.ROLE_ASSISTANT))
            } else {
                status = "Select Mentat again in Digital assistant app. If already selected, choose None first."
                assistantRequest.launch(Intent(Settings.ACTION_VOICE_INPUT_SETTINGS))
            }
        } catch (_: RuntimeException) {
            status = "Choose Mentat under Settings → Apps → Default apps → Digital assistant app."
        }
    }

    override fun onResume() {
        super.onResume()
        selected = MentatAssistant.selected(this)
        enabled = AppSettings(this).listeningEnabled
        // Special access can change in either direction while Settings is open.
        exactAlarmsAllowed = getSystemService(AlarmManager::class.java).canScheduleExactAlarms()
        alarmMuted = getSystemService(AudioManager::class.java).getStreamVolume(AudioManager.STREAM_ALARM) == 0
        if (intent.action == WakeRecovery.RESUME) {
            intent.action = null
            if (enabled && !WakeListenerService.running.value) startListener()
        }
    }

    @Composable
    private fun TimerSettings() {
        Text("Timers", style = MaterialTheme.typography.titleLarge)
        Text("Unlock this phone to manage timers. If several match, ask for a list and choose one.")
        if (exactAlarmsAllowed) {
            Text("Alarms & reminders access is on.")
        } else {
            var showInstructions by remember { mutableStateOf(false) }
            Text(
                "To start or change timers, allow Mentat under Alarms & reminders so timers ring on time. " +
                    "You can still list and cancel timers without access.",
            )
            Button(onClick = {
                try {
                    val uri = "package:$packageName".toUri()
                    startActivity(Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM, uri))
                } catch (_: RuntimeException) {
                    showInstructions = true
                }
            }) { Text("Open Alarms & reminders") }
            if (showInstructions) {
                Text("Open Android Settings → Apps → Special app access → Alarms & reminders → Mentat.")
            }
        }
        if (alarmMuted) {
            Text("Alarm volume is muted. Raise it in Android sound settings to start or change timers.")
        }
    }

    private var status by mutableStateOf("")
    private val permissions = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        if (it.values.all { granted -> granted }) startListener()
        else status = "Allow the microphone and notifications to enable hands-free listening."
    }

    private fun startListener() {
        if (getSystemService(KeyguardManager::class.java).isDeviceLocked) {
            status = "Unlock this phone to start listening."
            return
        }
        try {
            val started = WakeListenerService.start(this)
            enabled = AppSettings(this).listeningEnabled
            status = if (started) "" else "Check microphone and notification permissions, then try again."
        } catch (_: Exception) {
            status = "Could not start listening. Check microphone permissions."
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        val settings = AppSettings(this)
        setContent {
            val listening by WakeListenerService.running.collectAsState()
            // Stop can also come from the foreground notification while this screen is open.
            LaunchedEffect(listening) { enabled = settings.listeningEnabled }
            var enrolled by remember { mutableStateOf(settings.deviceToken != null) }
            // Never display an existing key or persist the field in savedInstanceState.
            var key by remember { mutableStateOf("") }
            MaterialTheme {
                Surface {
                    Column(
                        modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(24.dp),
                        verticalArrangement = Arrangement.spacedBy(16.dp),
                    ) {
                        Text("This phone", style = MaterialTheme.typography.headlineMedium)
                        Text(settings.tokenEndpointUrl)
                        if (!enrolled) {
                            Text("Use the unique device key assigned to this phone. Your server chooses the account.")
                            OutlinedTextField(
                                value = key,
                                onValueChange = { key = it.trim().take(65) },
                                label = { Text("Device key") },
                                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                                visualTransformation = PasswordVisualTransformation(),
                                singleLine = true,
                            )
                            Button(
                                enabled = key.matches(Regex("[0-9a-f]{64}")),
                                onClick = {
                                    try {
                                        settings.saveDeviceToken(key)
                                        enrolled = true
                                        key = ""
                                        status = "Key saved. Open Mentat again to make a call."
                                        startForegroundService(Intent(this@DeviceSetupActivity, PhoneCommandService::class.java))
                                    } catch (_: Exception) {
                                        status = if (enrolled) "Key saved. Reopen Mentat to start phone commands."
                                        else "Could not save key. Check that the endpoint uses HTTPS."
                                    }
                                },
                            ) { Text("Save device key") }
                        } else {
                            TimerSettings()
                            Text("Digital assistant", style = MaterialTheme.typography.titleLarge)
                            if (selected) {
                                Text("Mentat is your Android assistant.")
                            } else {
                                Button(onClick = ::chooseAssistant) { Text("Set Mentat as assistant") }
                            }
                            Text("Hey Google", style = MaterialTheme.typography.titleLarge)
                            Text("Listening uses extra battery. Turn off Google's own Hey Google listener to avoid a second response. Wait for Mentat’s cue before speaking.")
                            Text(
                                "When this phone detects “Hey Google”, it automatically sends your Mentat server up to " +
                                    "3 seconds of audio ending at detection plus the next 100 milliseconds. " +
                                    "The server checks the phrase before choosing which device answers.",
                            )
                            Text(
                                "Audio can include nearby speech, even on false triggers or when another device answers. " +
                                    "The server excludes the last 100 milliseconds from wake history and skips wake history for Justin’s phone.",
                            )
                            Text("As your Android assistant, Mentat can resume listening after updates and restarts. Stop listening turns this off.")
                            if (!listening && enabled) {
                                Text("Listening is paused.")
                                TextButton(onClick = {
                                    WakeListenerService.stop(this@DeviceSetupActivity)
                                    enabled = false
                                    status = ""
                                }) { Text("Stop listening") }
                            }
                            Button(onClick = {
                                if (listening) {
                                    WakeListenerService.stop(this@DeviceSetupActivity)
                                    enabled = false
                                    status = ""
                                } else {
                                    val needed = arrayOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
                                        .filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
                                    if (needed.isEmpty()) startListener() else permissions.launch(needed.toTypedArray())
                                }
                            }) { Text(if (listening) "Stop listening" else if (enabled) "Resume listening" else "Start listening") }
                            TextButton(onClick = {
                                WakeListenerService.stop(this@DeviceSetupActivity)
                                try {
                                    settings.saveDeviceToken("")
                                    enabled = false
                                    enrolled = false
                                    status = "Device key removed."
                                } catch (_: Exception) {
                                    status = "Unable to remove the key."
                                }
                            }) { Text("Remove device key") }
                        }
                        if (status.isNotEmpty()) Text(status)
                        TextButton(onClick = { finish() }) { Text("Done") }
                    }
                }
            }
        }
    }
}
