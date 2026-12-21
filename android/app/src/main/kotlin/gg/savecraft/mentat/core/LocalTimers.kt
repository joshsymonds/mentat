package gg.savecraft.mentat.core

import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.time.Instant
import java.util.UUID
import org.json.JSONArray
import org.json.JSONObject

interface TimerAlarms {
    class Muted : Exception()

    fun schedule(token: String, at: Long)
    fun cancel(token: String)
}

/** AlarmManager and the app use the same monotonic clock, including time spent asleep. */
class LocalTimers(
    directory: File,
    private val alarms: TimerAlarms,
    private val elapsed: () -> Long,
    private val now: () -> Instant,
    private val bootCount: () -> Int,
) {
    private val file = File(directory, "local-timers.json")

    private data class Timer(val id: String, val label: String?, val token: String, val due: Long) {
        fun describe(time: Long): JSONObject = JSONObject()
            .put("id", id).put("label", label)
            .put("remainingSeconds", (due - time + 999) / 1000)
    }

    private class State(
        val timers: MutableList<Timer> = mutableListOf(),
        val receipts: MutableMap<String, Long> = mutableMapOf(),
    )

    fun execute(command: PhoneCommand.ManageTimer): PhoneResult = synchronized(lock) {
        try {
            applyCommand(command)
        } catch (_: Exception) {
            command.result("timer storage or scheduling failed, outcome unknown")
        }
    }

    private fun applyCommand(command: PhoneCommand.ManageTimer): PhoneResult {
        val state = read()
        val wall = now()
        val time = elapsed()
        if (!wall.isBefore(command.expiresAt)) return command.result("expired")
        state.receipts.entries.removeAll { it.value <= wall.toEpochMilli() }
        if (command.id in state.receipts) return command.result("already applied")

        // Leave due records for the receiver, even if a list races alarm delivery.
        val matches = state.timers.filter {
            it.due > time &&
                (command.timerId == null || command.timerId == it.id) &&
                (command.label == null || command.label.equals(it.label, ignoreCase = true))
        }.sortedBy { it.due }
        if (command.operation == "list") return command.result(timers = matches, time = time)
        val previous = if (command.operation == "start") {
            if (state.timers.size >= MAX_TIMERS) return command.result("timer limit reached")
            null
        } else {
            if (matches.isEmpty()) return command.result("not found")
            if (matches.size > 1) return command.result("ambiguous", matches, time)
            matches.single()
        }

        // Persist the command id with the mutation until its wire deadline. Never
        // apply a duplicate start or delta, even after a lost result and restart.
        if (state.receipts.size >= 128) return command.result("too many timer requests")
        state.receipts[command.id] = command.expiresAt.toEpochMilli()
        if (previous != null) state.timers.remove(previous)
        val next = if (command.operation == "cancel") null else {
            val due = command.seconds?.let { time + it * 1000L }
                ?: (requireNotNull(previous).due + requireNotNull(command.deltaSeconds) * 1000L)
            if (due - time !in 1L..PhoneCommand.ManageTimer.MAX_SECONDS * 1000L) {
                return command.result("duration out of range")
            }
            Timer(
                previous?.id ?: UUID.randomUUID().toString(),
                previous?.label ?: command.label,
                UUID.randomUUID().toString(),
                due,
            )
        }

        // Each revision has a distinct PendingIntent. Until the atomic rename
        // succeeds only the previous alarm can ring, even if the process dies.
        if (next != null) {
            state.timers.add(next)
            try {
                alarms.schedule(next.token, next.due)
            } catch (_: SecurityException) {
                return command.result("exact alarm permission required")
            } catch (_: TimerAlarms.Muted) {
                return command.result("alarm volume is muted")
            }
        }
        try {
            write(state)
        } catch (failure: Exception) {
            if (next != null) runCatching { alarms.cancel(next.token) }
            throw failure
        }
        if (previous != null) runCatching { alarms.cancel(previous.token) }
        return command.result(timers = listOf(next ?: requireNotNull(previous)), time = time)
    }

    /** Claim once before sounding. A cancelled or superseded broadcast is harmless. */
    fun consume(token: String): Boolean = synchronized(lock) {
        val state = read()
        val removed = state.timers.removeAll { it.token == token && it.due <= elapsed() }
        if (removed) write(state)
        removed
    }

    private fun PhoneCommand.ManageTimer.result(
        error: String? = null,
        timers: List<Timer> = emptyList(),
        time: Long = 0,
    ): PhoneResult {
        val rows = JSONArray()
        timers.forEach { rows.put(it.describe(time)) }
        val detail = JSONObject().put("operation", operation).put("timers", rows).put("error", error)
        return PhoneResult(id, if (error == null) "ok" else "error", detail.toString())
    }

    private fun read(): State {
        if (!file.exists()) return State()
        val json = JSONObject(file.readText())
        // Elapsed time starts over and AlarmManager drops alarms on device reboot.
        if (json.getInt("boot") != bootCount()) return State()
        val timers = json.getJSONArray("timers")
        val receipts = json.getJSONObject("receipts")
        val state = State()
        for (i in 0 until timers.length()) {
            val row = timers.getJSONObject(i)
            state.timers.add(Timer(
                row.getString("id"), if (row.has("label")) row.getString("label") else null,
                row.getString("token"), row.getLong("due"),
            ))
        }
        receipts.keys().forEach { state.receipts[it] = receipts.getLong(it) }
        return state
    }

    private fun write(state: State) {
        val timers = JSONArray()
        state.timers.forEach {
            timers.put(JSONObject().put("id", it.id).put("label", it.label)
                .put("token", it.token).put("due", it.due))
        }
        val json = JSONObject().put("boot", bootCount()).put("timers", timers)
            .put("receipts", JSONObject(state.receipts))
        val pending = File(file.parentFile, "local-timers.new")
        FileOutputStream(pending).use {
            it.write(json.toString().toByteArray())
            it.fd.sync()
        }
        Files.move(pending.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }

    private companion object {
        const val MAX_TIMERS = 12
        val lock = Any()
    }
}
