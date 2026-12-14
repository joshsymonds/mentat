package gg.savecraft.mentat.core

data class TranscriptSegment(
    val id: String,
    val participantIdentity: String,
    val text: String,
    val final: Boolean,
    val streamOrder: Long = 0,
)

class Transcript {
    private val firstStream = mutableMapOf<String, Long>()
    private val segmentsById = linkedMapOf<String, TranscriptSegment>()

    val segments: List<TranscriptSegment>
        get() = segmentsById.values.sortedBy { firstStream.getValue(it.id) }

    fun update(segment: TranscriptSegment) {
        // A new speech recognition snapshot opens a new stream for the same turn.
        // Keep the first position, even if an older reader delivers its text late.
        firstStream[segment.id] = minOf(firstStream[segment.id] ?: segment.streamOrder, segment.streamOrder)
        val previous = segmentsById[segment.id]
        if (previous != null && (previous.final || previous.streamOrder > segment.streamOrder)) {
            return
        }
        segmentsById[segment.id] = segment
    }
}
