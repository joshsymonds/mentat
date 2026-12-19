package gg.savecraft.mentat

import android.Manifest
import android.app.KeyguardManager
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Bundle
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
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import gg.savecraft.mentat.session.AppSettings
import gg.savecraft.mentat.session.PhoneCommandService
import gg.savecraft.mentat.session.WakeListenerService

/** Only opened by our own settings button after ending the current call. */
class DeviceSetupActivity : ComponentActivity() {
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
            WakeListenerService.start(this)
            status = ""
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
                            Text("Hey Google", style = MaterialTheme.typography.titleLarge)
                            Text("Wake detection runs on this phone and uses extra battery. Turn off Google's own Hey Google listener to avoid a second response. Wait for Mentat’s cue before speaking.")
                            Text("When enabled, the microphone stays active until you stop listening or Android stops the service. Start it here again after a reboot.")
                            Button(onClick = {
                                if (listening) {
                                    WakeListenerService.stop(this@DeviceSetupActivity)
                                    status = ""
                                } else {
                                    val needed = arrayOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
                                        .filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
                                    if (needed.isEmpty()) startListener() else permissions.launch(needed.toTypedArray())
                                }
                            }) { Text(if (listening) "Stop listening" else "Start listening") }
                            TextButton(onClick = {
                                WakeListenerService.stop(this@DeviceSetupActivity)
                                try {
                                    settings.saveDeviceToken("")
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
