package gg.savecraft.mentat.core

import java.time.Instant
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class LocalTimersTest {
    @get:Rule val folder = TemporaryFolder()
    private val now = Instant.parse("2026-12-01T00:00:00Z")
    private var elapsed = 1000L
    private var sequence = 0
    private var allowed = true
    private val scheduled = mutableMapOf<String, Long>()
    private val alarms = object : TimerAlarms {
        override fun schedule(token: String, at: Long) {
            if (!allowed) throw SecurityException()
            scheduled[token] = at
        }

        override fun cancel(token: String) {
            scheduled.remove(token)
        }
    }

    private fun timers() = LocalTimers(folder.root, alarms, { elapsed }, { now }, { 1 })

    private fun command(operation: String, args: String = "") = PhoneCommand.parse(
        """{"kind":"manage_timer","id":"request-${sequence++}","expires_at":"2026-12-01T00:00:15Z","operation":"$operation"$args}""",
    ) as PhoneCommand.ManageTimer

    private fun run(operation: String, args: String = "", status: String = "ok"): JSONObject {
        val request = command(operation, args)
        val result = timers().execute(request)
        assertEquals(request.id, result.id)
        assertEquals(result.detail, status, result.status)
        return JSONObject(result.detail)
    }

    @Test fun survivesRestartAndUpdatesTheSameIdFromDeadlineOrNow() {
        val first = run("start", ""","seconds":90,"label":"Tea"""").getJSONArray("timers").getJSONObject(0)
        val id = first.getString("id")
        val oldAlarm = scheduled.keys.single()
        assertEquals("Tea", first.getString("label"))
        assertEquals(91000L, scheduled.getValue(oldAlarm))
        elapsed += 10500
        assertEquals(80, run("list").getJSONArray("timers").getJSONObject(0).getInt("remainingSeconds"))
        val moved = run("update", ""","label":"tea","deltaSeconds":-30""").getJSONArray("timers").getJSONObject(0)
        assertEquals(id, moved.getString("id"))
        assertEquals(61000L, scheduled.values.single())
        run("update", ""","timerId":"$id","seconds":60""")
        assertEquals(71500L, scheduled.values.single())
        run("update", ""","deltaSeconds":10""")
        assertEquals(81500L, scheduled.values.single())
        elapsed = 81500
        // Listing must not consume a due alarm before Android delivers it.
        assertEquals(0, run("list").getJSONArray("timers").length())
        assertFalse(timers().consume(oldAlarm))
        val latest = scheduled.keys.single()
        assertTrue(timers().consume(latest))
        assertFalse(timers().consume(latest))
    }

    @Test fun ambiguousMatchesRequireSelectionAndCancelledBroadcastsAreIgnored() {
        val tea = ""","seconds":30,"label":"tea""""
        val id = run("start", tea).getJSONArray("timers").getJSONObject(0).getString("id")
        val old = scheduled.keys.single()
        val second = run("start", tea).getJSONArray("timers").getJSONObject(0).getString("id")
        val error = run("cancel", ""","label":"Tea"""", "error")
        assertEquals("cancel", error.getString("operation"))
        assertEquals("ambiguous", error.getString("error"))
        val choices = error.getJSONArray("timers")
        assertEquals(2, choices.length())
        assertEquals(setOf(id, second), (0..1).map { choices.getJSONObject(it).getString("id") }.toSet())
        for (i in 0..1) {
            assertEquals("tea", choices.getJSONObject(i).getString("label"))
            assertEquals(30, choices.getJSONObject(i).getInt("remainingSeconds"))
        }
        run("update", ""","seconds":20""", "error")
        run("cancel", ""","timerId":"missing"""", "error")
        assertEquals(2, scheduled.size)
        run("cancel", ""","timerId":"$id"""")
        assertFalse(scheduled.containsKey(old))
        run("cancel")
        assertTrue(scheduled.isEmpty())
        elapsed += 30000
        assertFalse(timers().consume(old))
    }

    @Test fun validatesWireAndResultingDuration() {
        for ((op, args) in listOf(
            "start" to "", "start" to ""","seconds":0""", "start" to ""","seconds":86401""",
            "start" to ""","seconds":2.5""", "start" to ""","seconds":"2"""",
            "start" to ""","seconds":2,"timerId":"x"""", "cancel" to ""","label":"  """",
            "cancel" to ""","timerId":null""", "cancel" to ""","idTypo":"x"""",
            "list" to ""","seconds":5""", "update" to ""","seconds":5,"deltaSeconds":1""",
            "update" to ""","deltaSeconds":0""", "update" to "", "other" to "",
        )) assertThrows("$op $args", IllegalArgumentException::class.java) { command(op, args) }
        run("start", ""","seconds":5""")
        run("update", ""","deltaSeconds":-5""", "error")
        run("update", ""","deltaSeconds":86400""", "error")
        assertEquals(6000L, scheduled.values.single())
    }

    @Test fun expiredDeniedOrRepeatedCommandsCannotApplyEffects() {
        val start = command("start", ""","seconds":30""")
        assertEquals("error", timers().execute(start.copy(expiresAt = now)).status)
        assertTrue(scheduled.isEmpty())
        assertEquals("ok", timers().execute(start).status)
        assertEquals("error", timers().execute(start).status)
        val update = command("update", ""","deltaSeconds":5""")
        assertEquals("ok", timers().execute(update).status)
        assertEquals("error", timers().execute(update).status)
        allowed = false
        assertTrue(run("update", ""","seconds":10""", "error").getString("error").contains("permission"))
        assertEquals(36000L, scheduled.values.single())
        run("cancel")
        assertTrue(scheduled.isEmpty())
    }

    @Test fun failedPersistenceRollsBackTheReplacementAlarm() {
        run("start", ""","seconds":30""")
        val old = scheduled.toMap()
        folder.newFolder("local-timers.new")
        run("update", ""","seconds":45""", "error")
        assertEquals(old, scheduled)
        assertEquals(30, run("list").getJSONArray("timers").getJSONObject(0).getInt("remainingSeconds"))
    }

    @Test fun boundedListCanStillCancelByLabelAtCapacity() {
        repeat(12) { run("start", ""","seconds":60,"label":"Tea $it"""") }
        run("start", ""","seconds":1""", "error")
        val list = run("list")
        assertEquals(12, list.getJSONArray("timers").length())
        assertTrue(list.toString().length < 4096)
        run("cancel", ""","label":"tea 1"""")
        assertEquals(11, scheduled.size)
    }
}
