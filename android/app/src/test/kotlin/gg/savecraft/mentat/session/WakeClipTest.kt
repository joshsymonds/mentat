package gg.savecraft.mentat.session

import gg.savecraft.mentat.core.WakeVerdict
import kotlin.coroutines.CoroutineContext
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withContext
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class WakeClipTest {
    private val hit = WakeDetection(0.75f, active = true, headset = false)

    @Test
    fun existingReadsEndExactlyAtTheHitAfterMultipleWraps() = runTest {
        val clip = WakeClip()
        val end = 2 * 48_000 + 37
        var offset = 0
        var processed = 0
        val result = readWakeFrames(
            clip = clip,
            read = { frame ->
                check(offset < end)
                frame.fill(999)
                val count = minOf(1_037, end - offset)
                repeat(count) { frame[it] = (offset++).toShort() }
                count
            },
            process = { frame, count ->
                repeat(count) { assertEquals((processed++).toShort(), frame[it]) }
                if (processed == end) hit.confidence else null
            },
            available = { true },
            now = { currentTime },
        )
        assertEquals(hit.confidence, checkNotNull(result), 0f)
        val expected = ByteArray(96_000) { i ->
            val sample = end - 48_000 + i / 2
            (sample shr (8 * (i % 2))).toByte()
        }
        assertArrayEquals(expected, clip.takePcm())
        assertTrue(clip.takePcm().isEmpty())
    }

    @Test
    fun coldStartIncludesOnlyRealSamplesAcrossEmptyNonBlockingReads() = runTest {
        val clip = WakeClip()
        var reads = 0
        readWakeFrames(
            clip = clip,
            read = { frame ->
                when (++reads) {
                    1 -> {
                        frame[0] = Short.MIN_VALUE
                        frame[1] = -1
                        2
                    }
                    2 -> 0
                    else -> {
                        frame[0] = 0x1234
                        1
                    }
                }
            },
            process = { _, _ -> if (reads == 3) hit.confidence else null },
            available = { true },
            now = { currentTime },
        )
        assertArrayEquals(byteArrayOf(0, -128, -1, -1, 0x34, 0x12), clip.takePcm())
    }

    @Test
    fun stallDropsOldHistoryWithoutResettingDetection() = runTest {
        val clip = WakeClip()
        var time = 0L
        var reads = 0
        readWakeFrames(
            clip = clip,
            read = { frame ->
                frame[0] = (++reads).toShort()
                1
            },
            process = { _, _ ->
                time += 2_000
                if (reads == 2) hit.confidence else null
            },
            available = { true },
            now = { time },
        )
        assertEquals(2, reads)
        assertArrayEquals(byteArrayOf(2, 0), clip.takePcm())
    }

    @Test
    fun gapsFailuresMissingOffersAndStopClearBeforeTheNextCapture() = runTest {
        val captures = mutableListOf<WakeClip>()
        val listener = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { clip ->
                captures += clip
                clip.add(shortArrayOf(321), 1)
                when (captures.size) {
                    1 -> null
                    2 -> error("lost microphone")
                    3 -> hit
                    else -> awaitCancellation()
                }
            },
            claim = { id, _ -> WakeVerdict(id, won = true) },
            converse = { assertTrue(captures.last().takePcm().isEmpty()) },
        )
        val job = backgroundScope.launch { listener.run() }
        runCurrent()
        assertTrue(captures.single().takePcm().isEmpty())
        advanceTimeBy(1_001)
        assertTrue(captures[1].takePcm().isEmpty())
        advanceTimeBy(4_000)
        job.cancelAndJoin()
        assertEquals(4, captures.size)
        assertTrue(captures.last().takePcm().isEmpty())
    }

    @Test
    fun timeoutWipesClipWhileTheSocketIsStillBusyAndIgnoresLateOffers() = runTest {
        lateinit var clip: WakeClip
        val listener = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = {
                clip = it
                it.add(shortArrayOf(7), 1)
                hit
            },
            claim = { id, _ ->
                withContext(NonCancellable) { delay(5_000) }
                WakeVerdict(id, won = true) { throw AssertionError("late upload") }
            },
            converse = { throw AssertionError("late call") },
            uploads = WakeClipUploads(StandardTestDispatcher(testScheduler)),
        )
        backgroundScope.launch { listener.run() }
        advanceTimeBy(3_001)
        assertTrue(clip.takePcm().isEmpty())
        advanceTimeBy(2_000)
    }

    @Test
    fun uploadNeverBlocksCallsDropsOverlapAndReleasesBuffersEvenOnFailure() = runTest {
        val worker = PausedDispatcher()
        val captures = mutableListOf<WakeClip>()
        val calls = mutableListOf<Long>()
        val sent = mutableListOf<ByteArray>()
        val listener = WakeListener(
            serviceScope = backgroundScope,
            available = { true },
            detect = { clip ->
                captures += clip
                clip.add(shortArrayOf(captures.size.toShort()), 1)
                hit
            },
            claim = { id, _ ->
                val attempt = captures.size
                WakeVerdict(id, won = attempt != 3) { pcm ->
                    assertArrayEquals(byteArrayOf(attempt.toByte(), 0), pcm)
                    sent += pcm
                    if (attempt == 1) error("upload failed")
                }
            },
            converse = { calls += currentTime },
            uploads = WakeClipUploads(worker),
        )
        backgroundScope.launch { listener.run() }
        advanceTimeBy(3_001)
        assertEquals(listOf(0L, 3_000L), calls)
        assertTrue(sent.isEmpty())
        assertTrue(captures[1].takePcm().isEmpty())
        worker.runOne()
        assertTrue(captures[0].takePcm().isEmpty())
        assertArrayEquals(ByteArray(2), sent.single())
        advanceTimeBy(3_000)
        worker.runOne()
        assertEquals(2, sent.size)
        assertArrayEquals(ByteArray(2), sent.last())
        assertEquals(2, calls.size)
    }

    @Test
    fun stoppingBeforeDispatchWipesTheClipAndFreesTheUploadSlot() {
        val worker = PausedDispatcher()
        val uploads = WakeClipUploads(worker)
        val stopped = Job()
        val clip = WakeClip()
        var sent = false
        clip.add(shortArrayOf(7), 1)
        assertTrue(uploads.submit(CoroutineScope(stopped), clip) { sent = true })
        stopped.cancel()
        worker.runOne()
        assertTrue(!sent)
        assertTrue(clip.takePcm().isEmpty())

        val restarted = Job()
        val next = WakeClip()
        next.add(shortArrayOf(9), 1)
        assertTrue(uploads.submit(CoroutineScope(restarted), next) { sent = true })
        worker.runOne()
        assertTrue(sent)
        restarted.complete()
    }

    private class PausedDispatcher : CoroutineDispatcher() {
        private val queue = ArrayDeque<Runnable>()
        override fun dispatch(context: CoroutineContext, block: Runnable) {
            queue.addLast(block)
        }

        fun runOne() {
            assertEquals(1, queue.size)
            queue.removeFirst().run()
        }
    }
}
