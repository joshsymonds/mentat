package gg.savecraft.mentat.session

import android.app.Application
import android.app.KeyguardManager
import android.content.ContentProvider
import android.content.ContentValues
import android.database.Cursor
import android.database.MatrixCursor
import android.net.Uri
import android.app.NotificationManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import gg.savecraft.mentat.core.Attachment
import gg.savecraft.mentat.core.Boundary
import gg.savecraft.mentat.core.Clock
import gg.savecraft.mentat.core.ConversationRow
import gg.savecraft.mentat.core.MessageRow
import gg.savecraft.mentat.core.MessageStore
import gg.savecraft.mentat.core.CommandExecutor
import gg.savecraft.mentat.core.LocationSource
import gg.savecraft.mentat.core.PhoneLocation
import gg.savecraft.mentat.core.CommandStream
import gg.savecraft.mentat.core.ContactMatch
import gg.savecraft.mentat.core.ContactResolver
import gg.savecraft.mentat.core.IntentLauncher
import gg.savecraft.mentat.core.PhoneCommand
import gg.savecraft.mentat.core.PhoneResult
import gg.savecraft.mentat.core.SmsSendOutcome
import gg.savecraft.mentat.core.SmsSender
import java.io.File
import kotlinx.coroutines.runBlocking
import java.time.Instant
import javax.xml.parsers.DocumentBuilderFactory
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows
import org.robolectric.shadows.ShadowContentResolver
import org.robolectric.annotation.Config

@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class PhoneCommandServiceTest {
    @Before
    fun denyLocationPermissions() {
        val application = ApplicationProvider.getApplicationContext<Application>()
        Shadows.shadowOf(application).denyPermissions(
            android.Manifest.permission.ACCESS_FINE_LOCATION,
            android.Manifest.permission.ACCESS_COARSE_LOCATION,
        )
    }

    @Test
    fun startsForegroundOnPhoneBridgeChannelAndStopsStreamOnDestroy() {
        val stream = FakeCommandStream()
        FakePhoneCommandService.stream = stream
        FakePhoneCommandService.executor = testExecutor(RecordingIntentLauncher())
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()

        service.onStartCommand(Intent(), 0, 1)

        val manager = service.getSystemService(NotificationManager::class.java)
        assertTrue(manager.notificationChannels.any { it.id == "phone-bridge" })
        val shadow = Shadows.shadowOf(service)
        assertTrue(shadow.isLastForegroundNotificationAttached)
        assertEquals(2, shadow.lastForegroundNotificationId)
        assertEquals("phone-bridge", shadow.lastForegroundNotification.channelId)
        service.onDestroy()
        assertTrue(stream.closed)
    }

    @Test
    fun refusedLocationPermissionStartsForegroundWithSpecialUseOnlyAndAttachesStream() {
        val application = ApplicationProvider.getApplicationContext<Application>()
        Shadows.shadowOf(application).denyPermissions(
            android.Manifest.permission.ACCESS_FINE_LOCATION,
            android.Manifest.permission.ACCESS_COARSE_LOCATION,
        )
        val stream = FakeCommandStream()
        FakePhoneCommandService.stream = stream
        FakePhoneCommandService.executor = testExecutor(RecordingIntentLauncher())
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()

        service.onStartCommand(Intent(), 0, 1)
        Shadows.shadowOf(Looper.getMainLooper()).idle()

        assertEquals(ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE, service.foregroundServiceTypes.single())
        assertTrue(Shadows.shadowOf(service).isLastForegroundNotificationAttached)
        assertTrue(stream.handlerInvoked)
    }

    @Test
    fun grantedLocationPermissionIncludesLocationForegroundType() {
        val application = ApplicationProvider.getApplicationContext<Application>()
        Shadows.shadowOf(application).grantPermissions(android.Manifest.permission.ACCESS_FINE_LOCATION)
        val stream = FakeCommandStream()
        FakePhoneCommandService.stream = stream
        FakePhoneCommandService.executor = testExecutor(RecordingIntentLauncher())
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()

        service.onStartCommand(Intent(), 0, 1)

        assertEquals(
            ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION,
            service.foregroundServiceTypes.single(),
        )
    }

    @Test
    fun locationCommandReturnsUnavailableErrorWhenPermissionIsRefused() {
        val stream = FakeCommandStream().apply {
            command = PhoneCommand.Location("location-id", Instant.parse("2026-09-09T00:01:00Z"))
        }
        val location = PhoneLocation(
            source = object : LocationSource {
                override fun current(timeoutMs: Long) = null
                override fun lastKnown() = null
            },
            permissionGranted = { false },
        )
        FakePhoneCommandService.stream = stream
        FakePhoneCommandService.executor = testExecutor(RecordingIntentLauncher(), location)
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()

        service.onStartCommand(Intent(), 0, 1)
        Shadows.shadowOf(Looper.getMainLooper()).idle()

        assertEquals(PhoneResult("location-id", "error", "location unavailable"), stream.result)
    }

    @Test
    fun serviceExecutesOpenCommandAndPostsResult() {
        val stream = FakeCommandStream()
        val launcher = RecordingIntentLauncher()
        FakePhoneCommandService.stream = stream
        FakePhoneCommandService.executor = CommandExecutor(
            smsSender = AllowingSmsSender(),
            contactResolver = EmptyContactResolver(),
            intentLauncher = launcher,
            messageStore = EmptyMessageStore(),
            clock = FixedClock(Instant.parse("2026-09-09T00:00:00Z")),
        )
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()

        service.onStartCommand(Intent(), 0, 1)
        Shadows.shadowOf(Looper.getMainLooper()).idle()

        assertTrue(stream.handlerInvoked)
        assertEquals(listOf("https://example.test"), launcher.launchedUris)
        assertEquals(PhoneResult("open-id", "ok", "launched"), stream.result)
    }

    @Test
    fun registeredStreamChecksDeviceLockForEveryActionOnTheSameConnection() = runBlocking {
        val application = ApplicationProvider.getApplicationContext<Application>()
        val settings = AppSettings(application)
        settings.saveTokenEndpointUrl("https://example.test")
        settings.saveDeviceToken("a".repeat(64))
        val stream = FakeCommandStream()
        val launcher = RecordingIntentLauncher()
        FakePhoneCommandService.stream = stream
        FakePhoneCommandService.executor = testExecutor(launcher)
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()
        val keyguard = Shadows.shadowOf(service.getSystemService(KeyguardManager::class.java))
        keyguard.setIsDeviceLocked(false)
        service.onStartCommand(Intent(), 0, 1)
        Shadows.shadowOf(Looper.getMainLooper()).idle()
        assertEquals(PhoneResult("open-id", "ok", "launched"), stream.result)

        keyguard.setIsDeviceLocked(true)
        val deadline = Instant.parse("2026-09-09T00:01:00Z")
        val actions = listOf(
            stream.command,
            PhoneCommand.Sms("sms", "+15550100", "test", deadline),
            PhoneCommand.Navigate("nav", "test", "test", "place", 0.0, 0.0, deadline),
            PhoneCommand.Dial("dial", "+15550100", deadline),
            PhoneCommand.Timer("timer", 3, null, deadline),
            PhoneCommand.ManageTimer("local", deadline, "list"),
            PhoneCommand.Alarm("alarm", 1, 30, null, deadline),
            PhoneCommand.Location("loc", deadline),
            PhoneCommand.Conversations("conversations", 1, deadline),
            PhoneCommand.Messages("messages", "sms:1", 1, null, deadline),
            PhoneCommand.Search("search", "test", 1, null, deadline),
        )
        for (action in actions) {
            assertEquals(PhoneResult(requireNotNull(action.id), "error", "device locked"), stream.handle(action))
        }
        assertEquals(1, launcher.launchedUris.size)
        keyguard.setIsDeviceLocked(false)
        assertEquals("ok", stream.handle(stream.command).status)
        assertEquals(2, launcher.launchedUris.size)
        service.onDestroy()
    }

    @Test
    fun enrollmentReplacesLegacyStreamAndPreventsItsHandlerExecutingAnyMoreCommands() {
        val application = ApplicationProvider.getApplicationContext<Application>()
        val settings = AppSettings(application)
        settings.saveTokenEndpointUrl("https://example.test")
        settings.saveDeviceToken("")
        val legacy = FakeCommandStream()
        val launcher = RecordingIntentLauncher()
        FakePhoneCommandService.stream = legacy
        FakePhoneCommandService.executor = testExecutor(launcher)
        val service = Robolectric.buildService(FakePhoneCommandService::class.java).create().get()
        Shadows.shadowOf(service.getSystemService(KeyguardManager::class.java)).setIsDeviceLocked(true)
        service.onStartCommand(Intent(), 0, 1)
        Shadows.shadowOf(Looper.getMainLooper()).idle()
        assertEquals("ok", legacy.result?.status)
        assertFalse(legacy.closed)
        assertEquals(
            PhoneResult("local", "error", "enrollment required"),
            runBlocking { legacy.handle(PhoneCommand.ManageTimer("local", Instant.MAX, "list")) },
        )

        val registered = FakeCommandStream()
        FakePhoneCommandService.stream = registered
        settings.saveDeviceToken("b".repeat(64))
        Shadows.shadowOf(Looper.getMainLooper()).idle()
        assertTrue(legacy.closed)
        assertEquals(PhoneResult("open-id", "error", "device locked"), registered.result)
        assertThrows(kotlinx.coroutines.CancellationException::class.java) {
            runBlocking { legacy.handle(legacy.command) }
        }
        assertEquals(1, launcher.launchedUris.size)
        service.onDestroy()
        assertTrue(registered.closed)
    }

    @Test
    fun productionExecutorManagesLocalTimersWithoutAnOverlay() = runBlocking {
        val service = Robolectric.buildService(ProductionPhoneCommandService::class.java).create().get()
        val result = service.productionExecutor().execute(PhoneCommand.ManageTimer("list", Instant.MAX, "list"))
        assertEquals("ok", result.status)
        assertEquals(0, org.json.JSONObject(result.detail).getJSONArray("timers").length())
    }

    @Test
    fun productionExecutorUsesAndroidMessageStore() = runBlocking {
        val application = ApplicationProvider.getApplicationContext<Application>()
        Shadows.shadowOf(application).grantPermissions(android.Manifest.permission.READ_SMS)
        val provider = RecordingMmsSmsProvider()
        ShadowContentResolver.registerProviderInternal("mms-sms", provider)
        val service = Robolectric.buildService(ProductionPhoneCommandService::class.java).create().get()

        service.productionExecutor().execute(
            PhoneCommand.Conversations(
                id = "c",
                limit = 5,
                expiresAt = Instant.parse("2999-01-01T00:00:00Z"),
            ),
        )

        assertEquals(listOf("content://mms-sms/conversations?simple=true"), provider.queries)
    }

    @Test
    fun manifestDeclaresSpecialUseForegroundService() {
        val application = ApplicationProvider.getApplicationContext<Application>()
        val info = application.packageManager.getServiceInfo(
            android.content.ComponentName(application, PhoneCommandService::class.java),
            0,
        )
        assertEquals(
            ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE or
                ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION,
            info.foregroundServiceType,
        )
    }

    @Test
    fun manifestDeclaresSpecialUseForegroundServiceSubtype() {
        val application = ApplicationProvider.getApplicationContext<Application>()
        val propertyValue = try {
            application.packageManager.getProperty(
                SPECIAL_USE_PROPERTY,
                ComponentName(application, PhoneCommandService::class.java),
            ).string
        } catch (_: Exception) {
            manifestSpecialUsePropertyValue()
        }
        assertEquals(SPECIAL_USE_PROPERTY_VALUE, propertyValue)
    }

    class FakeCommandStream : CommandStream {
        var closed = false
        lateinit var handle: suspend (PhoneCommand) -> PhoneResult
        var handlerInvoked = false
        var result: PhoneResult? = null
        var command: PhoneCommand = PhoneCommand.Open(
            id = "open-id",
            uri = "https://example.test",
            expiresAt = Instant.parse("2026-09-09T00:01:00Z"),
        )

        override suspend fun run(handler: suspend (PhoneCommand) -> PhoneResult) {
            handle = handler
            handlerInvoked = true
            result = handler(command)
        }

        override fun close() {
            closed = true
        }
    }

    class FakePhoneCommandService : PhoneCommandService() {
        val foregroundServiceTypes = mutableListOf<Int>()

        override fun foregroundServiceType(): Int = super.foregroundServiceType().also {
            foregroundServiceTypes += it
        }

        override fun commandStream(): CommandStream = stream
        override fun commandExecutor(): CommandExecutor = executor

        companion object {
            lateinit var stream: FakeCommandStream
            lateinit var executor: CommandExecutor
        }
    }

    class ProductionPhoneCommandService : PhoneCommandService() {
        override fun commandStream(): CommandStream = FakeCommandStream()

        fun productionExecutor(): CommandExecutor = super.commandExecutor()
    }

    private class RecordingMmsSmsProvider : ContentProvider() {
        val queries = mutableListOf<String>()

        override fun onCreate(): Boolean = true

        override fun query(
            uri: Uri,
            projection: Array<out String>?,
            selection: String?,
            selectionArgs: Array<out String>?,
            sortOrder: String?,
        ): Cursor {
            queries += uri.toString()
            return MatrixCursor(arrayOf("_id", "recipient_ids", "date"))
        }

        override fun getType(uri: Uri): String? = null
        override fun insert(uri: Uri, values: ContentValues?): Uri? = null
        override fun delete(uri: Uri, selection: String?, selectionArgs: Array<out String>?): Int = 0
        override fun update(uri: Uri, values: ContentValues?, selection: String?, selectionArgs: Array<out String>?): Int = 0
    }

    private class EmptyMessageStore : MessageStore {
        override val hasPermission: Boolean = true
        override fun conversations(limit: Int): List<ConversationRow> = emptyList()
        override fun messages(threadId: Long, limit: Int, before: Boundary?): List<MessageRow> = emptyList()
        override fun search(query: String, limit: Int, before: Boundary?): List<MessageRow> = emptyList()
        override fun directThreadsFor(numbers: List<String>): List<Pair<Long, gg.savecraft.mentat.core.Participant>> = emptyList()
    }

    private class AllowingSmsSender : SmsSender {
        override val hasPermission: Boolean = true
        override suspend fun send(number: String, body: String, deadline: Instant): SmsSendOutcome =
            SmsSendOutcome.Sent
    }

    private class EmptyContactResolver : ContactResolver {
        override val hasPermission: Boolean = true
        override fun resolve(name: String): List<ContactMatch> = emptyList()
    }

    private class RecordingIntentLauncher : IntentLauncher {
        val launchedUris = mutableListOf<String>()
        override fun canDrawOverlays(): Boolean = true
        override fun launch(intent: Intent) {
            launchedUris += intent.dataString.orEmpty()
        }
    }

    private class FixedClock(private val instant: Instant) : Clock {
        override fun now(): Instant = instant
    }

    private fun testExecutor(
        launcher: IntentLauncher,
        phoneLocation: PhoneLocation? = null,
    ): CommandExecutor = CommandExecutor(
        smsSender = AllowingSmsSender(),
        contactResolver = EmptyContactResolver(),
        intentLauncher = launcher,
        messageStore = EmptyMessageStore(),
        clock = FixedClock(Instant.parse("2026-09-09T00:00:00Z")),
        phoneLocation = phoneLocation,
    )

    private fun manifestSpecialUsePropertyValue(): String {
        val manifest = File("src/main/AndroidManifest.xml")
        assertTrue(manifest.exists())
        val document = DocumentBuilderFactory.newInstance().newDocumentBuilder().parse(manifest)
        val services = document.getElementsByTagName("service")
        val service = (0 until services.length)
            .map { services.item(it) }
            .first { node ->
                node.attributes.getNamedItem("android:name")?.nodeValue ==
                    ".session.PhoneCommandService"
            }
        val properties = service.childNodes
        val property = (0 until properties.length)
            .map { properties.item(it) }
            .filter { it.nodeName == "property" }
            .first { node ->
                node.attributes.getNamedItem("android:name")?.nodeValue == SPECIAL_USE_PROPERTY
            }
        return requireNotNull(property.attributes.getNamedItem("android:value")?.nodeValue)
    }

    private companion object {
        const val SPECIAL_USE_PROPERTY = "android.app.PROPERTY_SPECIAL_USE_FGS_SUBTYPE"
        const val SPECIAL_USE_PROPERTY_VALUE =
            "persistent command channel to the owner's mentat daemon on the tailnet"
    }
}
