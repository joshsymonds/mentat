package gg.savecraft.mentat.session

import android.Manifest
import android.app.Application
import android.app.NotificationManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.provider.Settings
import android.service.voice.VoiceInteractionService
import androidx.activity.ComponentActivity
import androidx.test.core.app.ApplicationProvider
import gg.savecraft.mentat.DeviceSetupActivity
import gg.savecraft.mentat.MentatAssistant
import gg.savecraft.mentat.MentatSessionService
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class AssistantRecoveryTest {
    private lateinit var app: Application
    private lateinit var settings: AppSettings
    private val services get() = shadowOf(app)
    private val notifications get() = shadowOf(app.getSystemService(NotificationManager::class.java))

    @Before
    fun setUp() {
        app = ApplicationProvider.getApplicationContext()
        services.grantPermissions(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS)
        settings = AppSettings(app)
        settings.saveDeviceToken("a".repeat(64))
        select(true)
    }

    @After
    fun cleanUp() {
        settings.saveDeviceToken("")
        select(false)
    }

    private fun select(active: Boolean) {
        val name = ComponentName(app, MentatAssistant::class.java).flattenToShortString()
        Settings.Secure.putString(app.contentResolver, "voice_interaction_service", if (active) name else "")
        assertEquals(active, MentatAssistant.selected(app))
    }

    @Test
    fun onlyTheSystemCanBindAssistantAndSession() {
        val resolved = app.packageManager.queryIntentServices(
            Intent(VoiceInteractionService.SERVICE_INTERFACE).setPackage(app.packageName),
            PackageManager.GET_META_DATA,
        ).single().serviceInfo
        assertEquals(MentatAssistant::class.java.name, resolved.name)
        assertTrue(resolved.metaData.getInt("android.voice_interaction") != 0)
        for (info in listOf(resolved, app.packageManager.getServiceInfo(ComponentName(app, MentatSessionService::class.java), 0))) {
            assertTrue(info.exported)
            assertEquals("android.permission.BIND_VOICE_INTERACTION", info.permission)
        }
    }

    @Test
    fun selectionAloneCannotStartMicrophoneAndEnrollmentChangesRevokeConsent() {
        WakeListenerService.restore(app)
        assertNull(services.nextStartedService)
        settings.setListeningEnabled(true)
        settings.saveDeviceToken("b".repeat(64))
        assertFalse(AppSettings(app).listeningEnabled)
        settings.setListeningEnabled(true)
        settings.saveTokenEndpointUrl("https://replacement.test")
        assertFalse(AppSettings(app).listeningEnabled)
        settings.saveDeviceToken("c".repeat(64))
        assertFalse(AppSettings(app).listeningEnabled)
        settings.setListeningEnabled(true)
        settings.saveDeviceToken("")
        assertFalse(AppSettings(app).listeningEnabled)
    }

    @Test
    fun processRecreationRestoresOnceAndNotificationStopSurvivesTheNextRebind() {
        val ui = Robolectric.buildActivity(ComponentActivity::class.java).setup()
        assertTrue(WakeListenerService.start(ui.get()))
        val manual = checkNotNull(services.nextStartedService)
        ui.pause().stop().destroy()
        val original = Robolectric.buildService(WakeListenerServiceTest.FakeListener::class.java).create()
        original.get().onStartCommand(manual, 0, 1)
        assertTrue(AppSettings(app).listeningEnabled)
        original.destroy()
        assertFalse(WakeListenerService.running.value)
        WakeListenerService.restore(app)
        val recovered = checkNotNull(services.nextStartedService)
        val restarted = Robolectric.buildService(WakeListenerServiceTest.FakeListener::class.java).create()
        try {
            restarted.get().onStartCommand(recovered, 0, 1)
            restarted.get().onStartCommand(recovered, 0, 2)
            WakeListenerService.restore(app)
            assertEquals(1, restarted.get().starts)
            assertNull(services.nextStartedService)
            val stop = shadowOf(restarted.get()).lastForegroundNotification.deleteIntent
            restarted.get().onStartCommand(shadowOf(stop).savedIntent, 0, 3)
            assertFalse(AppSettings(app).listeningEnabled)
            WakeListenerService.restore(app)
            assertNull(services.nextStartedService)
        } finally {
            restarted.destroy()
        }
    }

    @Test
    fun queuedRecoveryCannotOverrideStopOrRoleLoss() {
        settings.setListeningEnabled(true)
        WakeListenerService.restore(app)
        val queued = checkNotNull(services.nextStartedService)
        select(false)
        WakeListenerService.restore(app)
        assertNull(services.nextStartedService)
        val listener = Robolectric.buildService(WakeListenerServiceTest.FakeListener::class.java).create()
        try {
            listener.get().onStartCommand(queued, 0, 1)
            assertEquals(0, listener.get().starts)
            select(true)
            WakeListenerService.stop(app)
            listener.get().onStartCommand(queued, 0, 2)
            assertEquals(0, listener.get().starts)
            assertFalse(AppSettings(app).listeningEnabled)
        } finally {
            listener.destroy()
        }
    }

    @Test
    fun recoveryNeverOpensACallAndRequiresMicrophoneAndNotificationAccess() {
        settings.setListeningEnabled(true)
        services.denyPermissions(Manifest.permission.RECORD_AUDIO)
        WakeListenerService.restore(app)
        assertNull(services.nextStartedService)
        assertNull(services.nextStartedActivity)
        val resume = shadowOf(notifications.allNotifications.single().contentIntent).savedIntent
        assertEquals(DeviceSetupActivity::class.java.name, resume.component?.className)
        assertEquals(WakeRecovery.RESUME, resume.action)
        services.grantPermissions(Manifest.permission.RECORD_AUDIO)
        services.denyPermissions(Manifest.permission.POST_NOTIFICATIONS)
        WakeListenerService.restore(app)
        assertNull(services.nextStartedService)
        WakeListenerService.stop(app)
        assertTrue(notifications.allNotifications.isEmpty())
    }

    @Test
    fun updatesAndRebootsOfferRecoveryWithoutStartingTheMicFromABroadcast() {
        for (action in listOf(Intent.ACTION_MY_PACKAGE_REPLACED, Intent.ACTION_BOOT_COMPLETED)) {
            val intent = Intent(action).setPackage(app.packageName)
            assertEquals(BootReceiver::class.java.name, app.packageManager.queryBroadcastReceivers(intent, 0).single().activityInfo.name)
            BootReceiver().onReceive(app, intent)
            assertTrue(notifications.allNotifications.isEmpty())
            assertEquals(PhoneCommandService::class.java.name, services.nextStartedService.component?.className)
            settings.setListeningEnabled(true)
            BootReceiver().onReceive(app, intent)
            assertEquals(PhoneCommandService::class.java.name, services.nextStartedService.component?.className)
            assertNotNull(notifications.allNotifications.single().contentIntent)
            assertNull(services.nextStartedService)
            WakeListenerService.stop(app)
        }
    }
}
