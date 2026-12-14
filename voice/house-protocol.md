# Household audio v1

Household issuance and validation are local library calls only. Worker
duplex and internal conversation dispatch remain disabled. There is no household HTTP endpoint or running transport here.
The Android issuer and public conversation and prepare routes are unchanged.
The reserved-session predicate describes a future guard and grants no access.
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
Response elapsed times use injected monotonic seconds.

## Direction and lifecycle

These are logical Python envelopes. Every event includes version house-v1 and
interaction_id. Reject unknown versions, stale IDs and unexpected directions.
The adapter makes a Routing decision before forwarding microphone data. Local
handling and rejection stay local. Only delegate allows a worker turn.

* Mic goes from adapter to worker. Speaker goes from worker to adapter with a
  fresh response_id UUID per response, shared by all its frames.
* Each stream starts at sequence 0 and sample_offset 0. Increment sequence by
  one per frame and offset by the number of mono samples in pcm_s16le, signed
  little-endian 16-bit bytes. rate_hz is samples per second. Keep a stable rate
  per stream. Speaker counters restart for each response. Reject gaps, duplicates
  and out-of-order frames.
* Progress returns from adapter to worker for the response_id. played_samples
  counts the contiguous prefix confirmed by the sink, monotonically and no
  further than sent audio. None means uncertain. Queuing, delivery and time
  estimates cannot confirm playback or what anyone heard.
* Either side can Cancel a response_id on interruption. Stop generation, flush
  queued sound and ignore late frames for that response. Teardown from either
  side ends the entire interaction, invalidates pending responses and releases
  resources. State transitions are disabled until implemented.

Sample rates below the API are illustrative. The probe must establish hardware
rates, frame sizes, buffering, latency, cancellation and sink reporting limits.

## Offline examples

From the repository root run `./voice/house_contract.py` to print the synthetic
projection. The adapter example constructs one delegated microphone frame.

```python
from voice.house_contract import adapter_example
identity, mic, routing = adapter_example()
```

The worker example consumes those values with a separate synthetic expectation.
It produces one speaker frame. Neither example issues a grant.

```python
from uuid import UUID
from voice.house_contract import Interaction, worker_example
expected = Interaction(UUID("11111111-1111-4111-8111-111111111111"),
                       "sat-1", "device-1", "Kitchen")
admission, speaker = worker_example(identity, mic, routing, expected)
assert speaker.interaction_id == mic.interaction_id
print(admission.projection())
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
