package gg.savecraft.mentat.session

import android.content.Context
import gg.savecraft.mentat.BuildConfig
import gg.savecraft.mentat.core.requireEnrollment
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.IOException
import java.nio.file.Files
import java.nio.file.NoSuchFileException
import java.nio.file.StandardCopyOption
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow

class AppSettings(context: Context) {
    private val preferences = context.getSharedPreferences(PREFERENCES_NAME, Context.MODE_PRIVATE)
    private val enrollment = context.noBackupFilesDir.toPath().resolve("device-enrollment")
    // A fresh install or a restored backup must never inherit microphone consent.
    private val wake = enrollment.resolveSibling("wake-enabled")
    private val pending = enrollment.resolveSibling("device-enrollment.new")

    val tokenEndpointUrl: String
        get() = preferences.getString(TOKEN_ENDPOINT_KEY, BuildConfig.MENTAT_TOKEN_ENDPOINT)
            ?: BuildConfig.MENTAT_TOKEN_ENDPOINT

    val deviceToken: String?
        get() = endpoint?.deviceToken

    // Keep the pair together across concurrent settings edits. Avoid a generated toString with the token.
    class Endpoint internal constructor(val baseUrl: String, val deviceToken: String?)

    /** Null means unreadable or stale enrollment. Only an absent file selects legacy mode. */
    val endpoint: Endpoint?
        get() = synchronized(lock) {
            val baseUrl = tokenEndpointUrl
            try {
                DataInputStream(Files.newInputStream(enrollment)).use { input ->
                    if (input.readUTF() != baseUrl) return@use null
                    val token = input.readUTF()
                    if (input.read() != -1) return@use null
                    requireEnrollment(baseUrl, token)
                    Endpoint(baseUrl, token)
                }
            } catch (_: NoSuchFileException) {
                Endpoint(baseUrl, null)
            } catch (_: IOException) {
                null
            } catch (_: IllegalArgumentException) {
                null
            }
        }

    val listeningEnabled: Boolean
        get() = synchronized(lock) { Files.isRegularFile(wake) && deviceToken != null }

    fun setListeningEnabled(enabled: Boolean) {
        synchronized(lock) {
            if (enabled) {
                check(deviceToken != null)
                if (!Files.exists(wake)) Files.createFile(wake)
            } else {
                Files.deleteIfExists(wake)
            }
        }
    }

    fun saveDeviceToken(value: String) {
        synchronized(lock) {
            if (value.isBlank()) {
                clearEnrollment()
            } else {
                val baseUrl = tokenEndpointUrl
                requireEnrollment(baseUrl, value)
                setListeningEnabled(false)
                try {
                    DataOutputStream(Files.newOutputStream(pending)).use { output ->
                        output.writeUTF(baseUrl)
                        output.writeUTF(value)
                    }
                    Files.move(pending, enrollment, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                } finally {
                    Files.deleteIfExists(pending)
                }
            }
            revision.value++
        }
    }

    fun saveTokenEndpointUrl(value: String) {
        synchronized(lock) {
            val endpointUrl = value.trim()
            val changed = endpointUrl.ifEmpty { BuildConfig.MENTAT_TOKEN_ENDPOINT } != tokenEndpointUrl
            if (changed) clearEnrollment()
            val editor = preferences.edit()
            if (endpointUrl.isEmpty()) {
                editor.remove(TOKEN_ENDPOINT_KEY)
            } else {
                editor.putString(TOKEN_ENDPOINT_KEY, endpointUrl)
            }
            editor.apply()
            if (changed) revision.value++
        }
    }

    private fun clearEnrollment() {
        setListeningEnabled(false)
        Files.deleteIfExists(pending)
        Files.deleteIfExists(enrollment)
    }

    companion object {
        private const val PREFERENCES_NAME = "mentat-settings"
        private const val TOKEN_ENDPOINT_KEY = "token-endpoint-url"
        private val lock = Any()
        private val revision = MutableStateFlow(0L)
        internal val changes = revision.asStateFlow()
    }
}
