package gg.savecraft.mentat.session

import gg.savecraft.mentat.core.WakeVerdict
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withContext
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class WakeClipTest {
    private val hit = WakeDetection(0.75f, active = true, headset = false)

    @Test
    fun lateMuteReportKeepsRecorderButDropsAudioAcrossTheGap() = runTest {
        val clip = WakeClip()
        var resets = 0
        var lastRead = -1L
        val result = readWakeFrames(
            clip = clip,
            read = { frame, limit ->
                if (currentTime == lastRead) 0 else {
                    lastRead = currentTime
                    frame.fill(if (currentTime < 500) 1 else 2)
                    limit
                }
            },
            process = { _, _ ->
                check(currentTime !in 260L..499L)
                if (currentTime >= 500) hit.confidence else null
            },
            available = { true },
            now = { currentTime },
            mediaActive = { currentTime in 260L..499L },
            resetDetector = { resets++ },
        )
        assertEquals(hit.confidence, checkNotNull(result), 0f)
        assertEquals(1, resets)
        val expected = ByteArray(2 * (1_280 + 1_600)) { if (it % 2 == 0) 2 else 0 }
        assertArrayEquals(expected, clip.takePcm())
    }

    @Test
    fun sustainedMediaStopsRecordingAndMediaDuringVerificationTailAbortsImmediately() = runTest {
        for (inTail in listOf(false, true)) {
            val clip = WakeClip()
            var processed = false
            val start = currentTime
            val result = readWakeFrames(
                clip = clip,
                read = { _, _ -> if (inTail) 1 else 0 },
                process = { _, _ -> processed = true; hit.confidence },
                available = { true },
                now = { currentTime },
                mediaActive = { !inTail || processed },
            )
            assertNull(result)
            if (inTail) assertEquals(start, currentTime)
            else assertTrue(currentTime - start in 250L..350L)
            assertCleared(clip)
        }
    }

    @Test
    fun fullRingEndsAtPartialTriggerReadAndTailDoesNotEvictHistory() = runTest {
        val clip = WakeClip()
        val end = 2 * 48_000 + 37
        var offset = 0
        var processed = 0
        val tailLimits = mutableListOf<Int>()
        val result = readWakeFrames(
            clip = clip,
            read = { frame, limit ->
                frame.fill(999)
                val count = if (offset < end) minOf(1_037, end - offset) else {
                    tailLimits += limit
                    limit
                }
                repeat(count) { frame[it] = (offset++).toShort() }
                count
            },
            process = { frame, count ->
                check(processed < end)
                repeat(count) { assertEquals((processed++).toShort(), frame[it]) }
                if (processed == end) hit.confidence else null
            },
            available = { true },
            now = { currentTime },
        )
        assertEquals(hit.confidence, checkNotNull(result), 0f)
        assertEquals(end, processed)
        assertEquals(listOf(1_280, 320), tailLimits)
        assertEquals(end + 1_600, offset)
        val expected = ByteArray(99_200) { i ->
            val sample = end - 48_000 + i / 2
            (sample shr (8 * (i % 2))).toByte()
        }
        assertArrayEquals(expected, clip.takePcm())
        assertNull(clip.takePcm())
    }

    @Test
    fun coldStartAndFragmentedTailUseOnlyRealSamplesWithoutScoringTheTail() = runTest {
        val clip = WakeClip()
        val quality = WakeQuality()
        var reads = 0
        val result = readWakeFrames(
            clip = clip,
            read = { frame, limit ->
                frame.fill(999)
                when (++reads) {
                    1, 2, 3, 4 -> {
                        frame.fill(-1)
                        880 // 220 ms, too short to score unless the tail leaks into quality
                    }
                    5 -> 0
                    6 -> {
                        frame[0] = Short.MIN_VALUE
                        1
                    }
                    7 -> {
                        frame.fill(0x1234)
                        1_001
                    }
                    8 -> 0
                    9 -> {
                        assertEquals(599, limit)
                        frame.fill(-2)
                        limit
                    }
                    else -> error("read past tail")
                }
            },
            process = { frame, count ->
                quality.add(frame, count)
                if (reads == 6) hit.confidence else null
            },
            available = { true },
            now = { currentTime },
        )
        assertEquals(hit.confidence, checkNotNull(result), 0f)
        assertEquals(40L, currentTime)
        assertNull(quality.score())
        val expected = ByteArray(7_040) { -1 } + byteArrayOf(0, -128) +
            ByteArray(2_002) { if (it % 2 == 0) 0x34 else 0x12 } +
            ByteArray(1_198) { if (it % 2 == 0) -2 else -1 }
        assertArrayEquals(expected, clip.takePcm())
    }

    @Test
    fun stallDropsOldHistoryAndRetainsOneSampleOfNewPreRoll() = runTest {
        val clip = WakeClip()
        var time = 0L
        var reads = 0
        readWakeFrames(
            clip = clip,
            read = { frame, limit ->
                frame.fill(3)
                if (++reads <= 2) {
                    frame[0] = reads.toShort()
                    1
                } else limit
            },
            process = { _, _ ->
                if (reads == 1) {
                    time += 2_000
                    null
                } else hit.confidence
            },
            available = { true },
            now = { time },
        )
        assertArrayEquals(byteArrayOf(2, 0) + ByteArray(3_200) { if (it % 2 == 0) 3 else 0 }, clip.takePcm())
    }

    @Test
    fun partialTailTimesOutEvenWithIntermittentProgress() = runTest {
        for (trickle in listOf(false, true)) {
            val clip = WakeClip()
            val start = currentTime
            var reads = 0
            val result = readWakeFrames(
                clip = clip,
                read = { frame, _ ->
                    frame[0] = 7
                    if (++reads <= 2 || (trickle && reads % 2 == 0)) 1 else 0
                },
                process = { _, _ -> hit.confidence },
                available = { true },
                now = { currentTime },
            )
            assertNull(result)
            assertEquals(500L, currentTime - start)
            assertCleared(clip)
        }
    }

    @Test
    fun missingLastSampleReadErrorsAndIneligibilityEvenOnFinalReadDiscardEverything() = runTest {
        for (failure in listOf("error", "overread", "stall", "before", "during", "after")) {
            val clip = WakeClip()
            var reads = 0
            var time = 0L
            lateinit var buffer: ShortArray
            val result = readWakeFrames(
                clip = clip,
                read = { frame, limit ->
                    buffer = frame
                    frame.fill(77)
                    when (++reads) {
                        1 -> 1
                        2 -> 1_280
                        3 -> 319
                        4 -> {
                            assertEquals(1, limit)
                            if (failure == "stall") time += 2_000
                            when (failure) {
                                "error" -> -6
                                "overread" -> 2
                                else -> 1
                            }
                        }
                        else -> error("unexpected read")
                    }
                },
                process = { _, _ -> hit.confidence },
                available = {
                    when (failure) {
                        "before" -> reads < 1
                        "during" -> reads < 2
                        "after" -> reads < 4
                        else -> true
                    }
                },
                now = { time },
            )
            assertNull(failure, result)
            val expectedReads = when (failure) {
                "before" -> 1
                "during" -> 2
                else -> 4
            }
            assertEquals(expectedReads, reads)
            assertTrue(buffer.all { it == 0.toShort() })
            assertCleared(clip)
        }
    }

    @Test
    fun manualTakeoverCancelsAPartialTailWithoutWaitingOrSending() = runTest {
        val mic = VoiceMicrophone()
        lateinit var capture: WakeClip
        lateinit var buffer: ShortArray
        var reads = 0
        val listener = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { clip ->
                capture = clip
                readWakeFrames(
                    clip = clip,
                    read = { frame, _ ->
                        buffer = frame
                        frame[0] = 42
                        if (++reads <= 2) 1 else 0
                    },
                    process = { _, _ -> hit.confidence },
                    available = { true },
                    now = { currentTime },
                )?.let { hit }
            },
            verify = { _, _, _ -> throw AssertionError("sent interrupted capture") },
            converse = { throw AssertionError("unexpected call") },
        )
        val job = backgroundScope.launch { mic.listen { listener.run() } }
        runCurrent()
        assertEquals(3, reads)
        mic.manual {
            assertEquals(0L, currentTime)
            assertTrue(buffer.all { it == 0.toShort() })
            assertCleared(capture)
        }
        job.cancelAndJoin()
    }

    @Test
    fun incompleteCapturesAndErrorsCannotSendOrContaminateTheNextVerification() = runTest {
        val captures = mutableListOf<WakeClip>()
        val sent = mutableListOf<ByteArray>()
        val listener = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { clip ->
                captures += clip
                clip.add(shortArrayOf(captures.size.toShort()), 1)
                clip.addTail(ShortArray(1_599) { 9 }, 1_599)
                when (captures.size) {
                    1 -> null
                    2 -> error("lost microphone")
                    3 -> hit
                    4 -> {
                        clip.addTail(shortArrayOf(-1), 1)
                        hit
                    }
                    else -> awaitCancellation()
                }
            },
            verify = { id, detection, pcm ->
                assertEquals(hit, detection)
                assertEquals(4, captures.size)
                assertCleared(captures.last())
                assertArrayEquals(byteArrayOf(4, 0) + ByteArray(3_198) { if (it % 2 == 0) 9 else 0 } +
                    byteArrayOf(-1, -1), pcm)
                sent += pcm
                WakeVerdict(id, won = true)
            },
            converse = { assertArrayEquals(ByteArray(3_202), sent.single()) },
        )
        val job = backgroundScope.launch { listener.run() }
        advanceTimeBy(6_001)
        job.cancelAndJoin()
        assertEquals(5, captures.size)
        assertEquals(1, sent.size)
        captures.forEach(::assertCleared)
    }

    @Test
    fun timeoutDiscardsLateWinAndWipesRequestWhenBlockingWorkExits() = runTest {
        lateinit var clip: WakeClip
        lateinit var sent: ByteArray
        val listener = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = {
                clip = it
                it.add(shortArrayOf(7), 1)
                it.addTail(ShortArray(1_600) { 8 }, 1_600)
                hit
            },
            verify = { id, _, pcm ->
                sent = pcm
                withContext(NonCancellable) { delay(5_000) }
                WakeVerdict(id, won = true)
            },
            converse = { throw AssertionError("late call") },
        )
        backgroundScope.launch { listener.run() }
        advanceTimeBy(3_001)
        assertCleared(clip)
        advanceTimeBy(2_000)
        assertArrayEquals(ByteArray(3_202), sent)
    }

    private fun assertCleared(clip: WakeClip) {
        assertEquals(1_600, clip.remainingTail)
        // A fresh one-sample capture must have no residual pre-roll.
        clip.add(shortArrayOf(5), 1)
        clip.addTail(ShortArray(1_600) { 6 }, 1_600)
        assertEquals(3_202, checkNotNull(clip.takePcm()).size)
    }
}
