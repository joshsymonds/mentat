# Household audio v1

Household issuance and validation are local library calls only. Worker
duplex and internal conversation dispatch remain disabled. There is no household HTTP endpoint or running transport here.
The Android issuer and public conversation and prepare routes are unchanged.
The reserved-session predicate guards public requests and grants no access.
Existing tailnet trust assumptions still apply.

## Identity and authority

Use a fresh non-nil UUID per interaction. An issuer must bind it to the approved
satellite, device and area before granting access. The worker needs an independent
trusted expectation keyed by room, including the original context. Check expiry
and match the observed room and participant before dispatch. Missing approval,
missing expectation or any mismatch means rejection. Never derive approval from
adapter metadata, transcripts, a session prefix or an area label.

The JSON projection contains only these string fields.

| Field | Meaning |
| --- | --- |
| version | house-v1 |
| interactionId | canonical lowercase hyphenated UUID |
| room | house-v1- followed by interactionId |
| participant | adapter- followed by interactionId |
| sessionId | voice- followed by room |
| satellite, device, area | nonempty printable context from the trusted binding |
| surface | home-assistant |
| approval | household |

This projection carries neither a token nor a personal user. It is descriptive,
never proof of admission. Internal dispatch pairs trusted admission with text.
Each turn retains household authority. No conversation or permission is inherited
from a phone. Injected issuer clocks and grant expiry use Unix seconds.
Response clocks use injected monotonic seconds.

## Direction and lifecycle

These are logical Python envelopes. Every event includes version house-v1 and
interaction_id. Reject unknown versions, stale IDs and unexpected directions.
Use one serialized Session per independently verified Admission. Mic frames
can continue during playback and correction. The adapter submits each Final
with a strictly increasing nonnegative utterance number and its exact text.
A newer final supersedes pending routing and fences the previous response.

HA gets first refusal on each final. Report its outcome once with the same
Final. Only Local.UNHANDLED produces a Dispatch containing trusted admission,
final and response identity. Local.HANDLED, Local.UNCERTAIN and unknown status
consume the decision locally. Report missing feedback as UNCERTAIN. A coarse
Routing(DELEGATE) in the shared example alone cannot authorize dispatch.
Reject stale and repeated decisions. Consume the opportunity before sending.
A missing action result stays uncertain even after cancellation. Never replay
a dispatch. Record a completed result once, independently of audio playback.

* Mic goes from adapter to worker. Speaker goes from worker to adapter with a
  fresh response_id UUID per response, shared by all its frames.
* Each stream starts at sequence 0 and sample_offset 0. Increment sequence by
  one per frame and offset by the number of mono samples in pcm_s16le, signed
  little-endian 16-bit bytes. rate_hz is samples per second. Keep a stable rate
  per stream. Speaker counters restart for each response. Reject gaps, duplicates
  and out-of-order frames.
* Progress returns from adapter to worker for the response_id. played_samples
  counts the contiguous prefix confirmed by the sink, monotonically and no
  further than sent audio. Missing feedback starts as None. Report lost feedback as None while
  retaining the last confirmed lower bound. Queuing, delivery and time
  estimates cannot confirm playback or what anyone heard. Generated text, caption
  previews and worker cancellation supply no sink evidence either.
* Either side can Cancel a response_id on interruption. Stop generation, flush
  queued sound and ignore late frames for that response. Teardown from either
  side ends the entire interaction, invalidates pending responses and releases
  resources. Repeated teardown is harmless, including before any response.
  Keep completed results. Reject all further work on this interaction.
  Generation and sink operations are endpoint responsibilities beyond this
  offline model.

Sample rates below the API are illustrative. The probe must establish hardware
rates, frame sizes, buffering, latency, cancellation and sink reporting limits.

## Offline examples

From the repository root run `./voice/house_contract.py` to print the synthetic
projection. Run both Python blocks together. The adapter supplies synthetic
audio and an explicit HA outcome for the final.

```python
from voice.house_contract import adapter_example
from voice.house_responses import Final, Local

identity, mic, routing = adapter_example()
final = Final(identity.interaction_id, 0, "What is for dinner?")
status = Local.UNHANDLED
```

The worker uses a separate synthetic expectation. The shared helper supplies
an example speaker frame for the round trip. Only emit it after dispatch.
The adapter then confirms one sample and ends the interaction.

```python
from uuid import UUID
from voice.house_contract import Interaction, Progress, Teardown, worker_example
from voice.house_responses import Session, transition

expected = Interaction(UUID("11111111-1111-4111-8111-111111111111"),
                       "sat-1", "device-1", "Kitchen")
admission, speaker = worker_example(identity, mic, routing, expected)
session = Session(admission)
session.receive(mic)
session.receive(final)
def clock():
    return 0.0

dispatch = session.route(final, status, clock=clock, new_id=lambda: speaker.response_id)
assert dispatch is not None
active = dispatch.response
transition(active, speaker, state=session, clock=clock)
progress = Progress(active.interaction_id, active.response_id, 1)
transition(active, progress, state=session, clock=clock)
session.teardown(Teardown(active.interaction_id))
```

## One approved join

Run both blocks in the same voice-env Python session from the repository root.
The issuer example uses ephemeral credentials. Supply a dedicated LiveKit API
key and secret (at least 32 bytes) separately from phone credentials in a real
integration. Only the trusted local start handler may choose WAKE or PHYSICAL
after explicit approval and resolve the binding from trusted configuration.

```python
import secrets
from voice.house_rooms import ApprovedStart, HouseRooms, Participant

now = 1000
rooms = HouseRooms("example-house", secrets.token_bytes(64), lambda: now)
grant = rooms.issue(ApprovedStart.PHYSICAL, "sat-1", "device-1", "Kitchen")
```

The receiver uses the same trusted registry. Here we simulate the observed
room, sole remote participant and data sender. A future receiver must obtain
these independently from LiveKit and the original signed grant through trusted
local coordination. Participant attributes alone cannot establish admission.

```python
from voice.house_contract import Admission, Approval

identity = grant.identity
room = identity.room
attrs = Admission(identity, room, identity.participant, Approval.HOUSEHOLD).projection()
peer = Participant(identity.participant, "example-sid", attrs)
membership = rooms.admit(room, grant.token, [peer])
admission = membership.check(room, [peer], peer.sid)
assert admission.projection()["surface"] == "home-assistant"
membership.close()
```

Use Unix seconds for the clock. Each HS256 grant joins one room for a
single admission attempt within 60 seconds. Losing the registry loses all
pending approvals. The lifetime limits joining. For the active interaction,
serialize callbacks and call check on every membership, metadata and
attribute change and before processing each data item with its actual sender
SID. Stop on rejection and close on teardown. Keep credentials, grants and
audio out of logs. Only the validated projection belongs at the server seam.

The phone worker checks the assigned job room before audio setup. Production
accepts only android- rooms. Explicit connect --room must match the assigned
room and cannot select a reserved household room.

## Spoken profiles

The single planned resource is `voice/spoken-style.txt`. Each template
(`prompt.md` and `voice/persona.md`) must contain exactly one literal
`{{SPOKEN_STYLE}}` marker when enabled. Loading reads the resource separately.
Pure rendering substitutes the supplied style once and must reject empty style,
missing or repeated markers and unresolved markers. Phone and household profiles
pair their respective surfaces with speech settings. They convey no approval.
Loading and rendering currently fail closed. Active templates remain unchanged.

## Disabled worker ports

Allocate one Conversation per trusted Admission. Inject a monotonic clock in
seconds and a fresh non-nil UUID source, plus asynchronous sleep in Ports.
Use deterministic fakes and awaitable barriers for offline tests. The credential-free
open_worker stub refuses activation. No listener or household job is registered.

The explicit factory is `voice.house_live.open_household_worker` (flat staging
uses `house_live`). Supply HouseRooms, its original Grant, an independent
Observation and keyword arguments api_key, send, connect, eligible and clock.
After admission, async connect(admission) returns an already connected
asyncio reader and writer dedicated to that interaction. Provision the peer
independently with the same trusted binding for serveHouseChannel. Never
bootstrap it from a dispatch. The worker owns both ends of its local I/O
lifetime. Await close on disconnect or shutdown, including after errors.

Call observe, receive and decision on the returned worker in callback order.
The synchronous send callback queues HA finals and adapter output as below.
After confirmed playback, allow_followup(observation) checks membership and
requires the trusted synchronous eligible(admission) to return True for this
opportunity. Denial ends the interaction. Corrections during output stay in
the same session. The controller submits successive sentences with continuous
sample and sequence counters within each response.

From the repository root with Node dependencies installed, run
`bash scripts/house-voice-check worker-integration` for connected synthetic
streams, `bash scripts/house-voice-check R3` for authority and isolation and
`bash scripts/house-voice-check R4` for delayed playback and interruption.
These checks make no claims about physical performance.

Serialize membership changes and input with an Observation of the actual
room, peers and sender SID. Check Membership before opening resources and
before accepting each item. Close on mismatch or disconnect. Feed Mic while
output is pending. Speech emits genuine Onset independently of numbered
Final values. Give each final to Session.receive and HA first. Only its
matching Local.UNHANDLED can produce a Dispatch through Conversation.route.

Stream daemon events for that response. Synthesis yields exact text segments
with contiguous Speaker frames. Sink.enqueue only queues audio. Apply delayed
Progress via Conversation.apply. None means unknown even when a lower bound
survives. On onset fence the response, cancel its daemon and synthesis work
and discard queued samples by Cancel. Session.complete retains observed
results independently of speech. Never retry an uncertain dispatch. Use
Session.teardown even when idle and close all resources on exit.

## Private stream framing

Both HouseChannel constructors require independent trusted admission for one
interaction. Use compact UTF-8 JSON objects with unique keys and one LF per
frame. All frames carry interactionId and kind. Worker controls are dispatch
with responseId and request (exact HouseDispatch admission projection and
text), cancel with responseId, and teardown without responseId. IDs use
canonical lowercase non-nil UUIDs. The server validates the projection and
uses its own binding. Only server code can invoke dispatchHousehold.
After admission the private channel starts its isolated child without
a user message. Tool authority begins only on dispatch. Channel shutdown
closes the child even if every request was handled locally.
Cancellation still applies to the latest response after generation ends.
Before a subsequent dispatch the server drains the cancelled turn and drops
the private SDK child. The same verified interaction starts a fresh child
without resuming the unseen reply. An ordinary completed follow-up can
reuse the current child.

Return kind event with responseId and an event object from the existing
daemon wire encoder. Feed DaemonEvent.wire to TurnStream for that response.
The outer IDs correlate replies. A nested done.session_id is SDK data and
never selects a conversation. The stream owner must consume each dispatch
once, check active response IDs before cancellation or delivery, and close
on malformed frames, foreign identity, teardown or EOF. Codecs perform no
I/O and grant no authority.

## Room and speech callbacks

Live admission remains disabled. A trusted host can construct one
`HouseRoom.open` with the issuer registry, original grant, independent
Observation, explicit speech key and two nonblocking callbacks. Capture a fresh
snapshot of the room and peer attributes for each callback. Use the actual
track or packet sender SID. On a single event loop deliver every membership
change to `observe`, incoming Mic, Progress, Cancel and Teardown to `receive`,
and disconnect to `close`. Never coalesce changes. Failure or overflow ends
this interaction. The owner must also close its Conversation and daemon port.

Use the room as Sink and HomeAssistant and its `speech` for both Speech and
Synthesis. The host's `send` queues Speaker, Cancel and Teardown to the adapter
and Final to HA. Bound that queue and raise on overflow. Return the exact
Final with HA's Local outcome through `decision`, reporting UNCERTAIN on
missing feedback. The `interrupted` callback forwards verified remote
cancellation to the response owner. Only sink feedback supplies progress.

Supply processed 16 kHz mono mic packets of 5–20 ms throughout playback.
Highly correlated copies of recent speaker PCM become equal-duration silence
before both Silero onset detection and continuous Scribe transcription.
During playback, including gaps between segments, a person can interrupt
with ordinary speech. Silero must detect sustained speech and the last
100 ms of microphone input must be distinct from the speaker reference.
A growing Scribe partial that preserves at least two distinct-from-reply
words can then stop playback. Only a final transcript reaches routing.
An independent final can also interrupt directly. Explicit corrections such
as “stop” or “actually” remain a fallback if local speech evidence is weak.
Once playback ends, ordinary follow-ups are allowed. VAD alone remains
suppressed for two seconds after the last audio frame. Partial text stays
in the worker.
The echo filter compares the last 64 output words, including incomplete
trailing words, close spellings, articles and fillers. A spoken cue can
also be filtered as echo. Accepted finals keep their original text
and receive consecutive sequence numbers. These checks cannot distinguish
every echo or a nearby TV from a person.
The household profile and shared instructions stay separate from phone state.

Submit the response text once to synthesis. The household worker preserves
ordinary sentences, including titles and decimal numbers across text deltas.
Above 36 words or 240 characters the synthesizer prefers a clause break,
then whitespace. Each request yields one segment with at most 20 seconds of
16 kHz PCM in frames of at most 20 ms. Segment bounds come from actual
sample counts. After the first frame of a daemon reply segment is enqueued,
the worker can prepare one subsequent segment while the current one plays.
Only enqueued segments enter the echo reference. Cancellation discards
prepared audio and stops an active request. The pinned dialogue model runs at native speed.

## Interrupted household replies

TurnController runs inside one admitted conversation. The adapter checks
membership before passing input to receive. Keep feeding the continuous mic
stream through genuine Onset and Final. Onset immediately invalidates the
old reply and pending HA decision. Backend cancellation, synthesis cancellation
and sink discard carry the old response ID and run independently of input.
Adapters must honor that fence even if a start or enqueue races cancellation.
Teardown joins outstanding work and releases the conversation. After successful
generation and fully confirmed playback, the adapter must call allow_followup
only for an independently eligible follow-up or close the controller.

A direct correction delegated after interruption carries an audible prefix estimate.
Each segment ends at the final frame's sample offset plus its mono sample
count. Include consecutive whole segments ending at or below the confirmed
sink prefix, up to 1024 characters. Missing or lost progress is explicitly
uncertain and leaves any prior lower bound intact. Even a confirmed sample
count cannot prove what someone heard. Captions, generation, queuing and
elapsed time contribute nothing to this field.

For a paced sink, call written(response, samples) on each successful write
credit. Keep this count separate from sink confirmation. Only whole segments
ending at least two seconds of audio before that count can supply additional
context in unconfirmed_earlier_audio. This heuristic allows for recognition
and buffering delays. It cannot establish what someone heard. Prefer recent
segments within the remaining 1024-character budget. Never include pending
synthesis or a partially delivered segment. After an authorized end of
delivery, finish_delivery can retire a fully written response without
changing its confirmed sample count. Follow-up eligibility still applies.

The correction request includes the previous request and up to two earlier
exchanges since the last local turn, omitting historical requests longer than
1024 characters. Historical data grants no authority. The model should
reintroduce uncertain details and ask when it lacks a point to resume.

When HA handles a request or its outcome is uncertain, clear both the
interrupted reply and earlier exchanges from correction context. This also
applies when speech supersedes a pending decision since HA may have acted.
Ignore duplicate finals. The room accepts and discards one exact late
decision per superseded final for up to 16 pending old requests. A second
answer, changed final, or foreign sender still closes the room. After
completed playback a local turn retires the latest private child through
daemon cancellation alone. The next delegation carries
`previous: null` and a one-time instruction to clarify ambiguous references
and respect explicitly named targets. Keep local speech and HA replies out
of the prompt. A local decision alone cannot establish that an action succeeded.

Record observed tool results independently of audio. Keep errors distinct
from completions and outstanding calls uncertain. An interrupted stream can
have completed actions and still have an uncertain overall outcome. Never
automatically retry. Carry at most eight recent action records with fields
limited to 256 characters into the correction request. Reject requests over
4096 characters rather than executing partial commands. Use only household
instructions. Activation remains disabled.
