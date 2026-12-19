# Mentat

A personal assistant daemon: Claude as the brain, your infrastructure as the body.

Mentat supervises persistent [Claude Code](https://code.claude.com) sessions through
the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) and exposes
them as a streaming conversation API. Surfaces (Home Assistant voice, chat, Signal)
are HTTP clients; tools arrive via MCP; the agentic harness is Claude Code itself.

## History

- **v1** (2025, archived on [`go-2025`](https://github.com/Veraticus/mentat/tree/go-2025)):
  53,000 lines of Go building queueing, validation, and session reliability the
  platform didn't yet provide.
- **v2** (2026, archived on [`go-v2`](https://github.com/Veraticus/mentat/tree/go-v2)):
  ~1,900 lines of Go supervising claude CLI children over the stream-json protocol.
  Small because the platform caught up; retired because the Agent SDK absorbed the
  protocol layer, the permission server, and the respawn machinery.
- **v3** (current): TypeScript on the Agent SDK. Permission policy is an in-process
  callback, protocol drift is a version bump, and upcoming in-process tools (memory)
  are plain functions.

## Development

```sh
just lint   # eslint (strict-type-checked) + tsc --strict + knip
just test   # vitest, offline — no claude binary, no network
```

Testing is fixture-based: the backend takes an injectable query function, and tests
replay SDK message streams recorded from real turns (`test/fixtures/*.jsonl`).
To record a new fixture:

```sh
MENTAT_CLAUDE_BIN=$(command -v claude) node scripts/record-fixture.ts <name>
```

It spends real tokens (a few cents at haiku). Never hand-author fixtures.

The **Live smoke** workflow is `workflow_dispatch`-only: run it when bumping the
pinned SDK version or claude binary — it drives one real conversation (streaming,
resume-across-restart, isolation probe) and needs a `CLAUDE_CODE_OAUTH_TOKEN`
repository secret (`claude setup-token`).

## Running

Configuration is environment-first; every knob is a `MENTAT_*` variable:

```sh
MENTAT_CLAUDE_BIN=/path/to/claude \
MENTAT_MODEL=claude-haiku-4-5 \
MENTAT_STATE_PATH=/var/lib/mentat/state.json \
npm start
```

`POST /v1/conversation` with `{"session_id","text","meta"}` streams the turn as
NDJSON; `GET /healthz` reports liveness. See `src/config.ts` for the full surface.

The entire `voice-house-v1-` session prefix is reserved, including malformed IDs.
Conversation and prepare reject reserved selections. Phone tokens keep their
`android-` rooms. Only internal server code can dispatch an approved interaction
with home-assistant authority and trusted satellite, device and area. This path
has no HTTP route and is disabled in the daemon. Reserved sessions never adopt
prepared children or use the ordinary resume file.

`POST /v1/prepare` with `{"meta","effort","model"}` spawns the house session ahead
of the household's next turn and answers `202` without waiting for the spawn. Only
`meta.surface` `home-assistant` is accepted (`400` otherwise); a backend without it
answers `404`. The prepared session is held apart from `MENTAT_MAX_SESSIONS`: it is a
no-op while one is already prepared or spawning, or while live sessions are at the
cap. The next ordinary home-assistant turn with no conversation of its own and the same
effort and model adopts it; a prepared session still unadopted after 60 s closes
with no memory write-up.

## Voice context

On an ordinary Home Assistant Assist turn, a satellite and its input device
must agree on the room. Mentat can then see counts of recently reporting
lights and whether media playback was reported. Only eligible, Assist-exposed
devices with readings from the last five minutes contribute. A count covers
reporting entities and can be incomplete. The snapshot grants no permissions.
The experimental duplex path does not send these observations.

### Voice routing

Registered Android calls and household speakers use the same local clock
and date answers when the current question reaches Mentat. The phone sends
its time zone at call start. A missing or invalid zone uses the home clock.
English phone requests for a single unambiguous timer go to that phone.
Android can confirm launching its timer app. Speaker timers stay on Assist.

The worker supplies a separate current utterance and a unique turn ID for
eligible English calls. The daemon only accepts these from a registered
worker on a bound phone call. It checks that the utterance matches the last
question, then reserves the ID for the call's lifetime. History cannot
trigger this dispatch. Simple household requests go to the loopback Assist
intent endpoint using the existing Home Assistant credential. Name a room
or device, for example “turn on the kitchen lights”. Assist checks exposed
targets and restricts control to lights, fans, climate and media players.
Only a definite miss falls through to the upstream model. An uncertain
outcome ends the turn without a retry. The model keeps each surface's
existing tool permissions. No local generative model is used.

### Shared everyday recall

Assist sessions (`ha-`), verified duplex speaker requests, prestarted phone or desktop voice calls
(`voice-android-`) and text chats (`chat-` with surface `chat`) can use the same
everyday facts. The daemon never loads the whole index into a conversation's
system prompt. Only the current question drives automatic recall. A named
question needs a matching fact unless it explicitly asks for an overview.
An unnamed topic needs two distinct terms in the same fact. Routine controls,
driving calls, nonstandard voice modes and unclear question boundaries skip
retrieval. The daemon waits up to 75 ms. Neither private records nor other
devices' transcripts are searched. Matching uses local text processing and
passes selected facts to the configured upstream model.

The daemon measures text after formatting, in UTF-8 bytes.

| Input | Maximum | At the limit |
| --- | --- | --- |
| System instructions including surface and HA reference | 32 KiB | Omit the optional reference first. Reject oversized required instructions. |
| Each user message including context | 32 KiB | Omit optional context first. Return HTTP 413 for an oversized question. |
| Automatic recall | 2 facts and 1 KiB per request, 4 KiB per live child | Omit repeat payloads and skip results that do not fit. |
| Retained exchanges for a transcript write-up | 8 exchanges and 12 KiB | Keep complete recent exchanges including JSON escaping. |
| Each background memory write-up message | 32 KiB | Skip an oversized write-up. |

These limits cover Mentat's own prompts. Claude manages accumulated session
history and tool results separately. Memory maintenance can still consult
the index to avoid duplicate records. Transcript write-ups exclude injected
context. A forget stops new retrieval of a removed fact. Earlier turns may
still contain it in model or saved session history.

The internal topic handoff is disabled in the daemon. It holds one explicit
topic label in memory for up to 36 hours. A fresh session can consume it once
for a tool-free answer. A successful memory forget, explicit clear or daemon
restart discards the bookmark. Enabling this requires an adapter that verifies
the owner, personal device, mode and explicit choice to save or continue.
Ordinary conversation metadata cannot establish those facts.

The offline integration test in `test/context-flow.test.ts` uses a disposable
store and a fake model. The [listening cases](voice/tests/test_house_profiles.py)
cover tone and timing for later human review.

## Automatic memory updates

An idle write-up can create a record or add information while retaining
existing fields, facts and provenance. Correcting or removing details
reserves that identity for explicit edits across both memory tiers.
An explicit edit still needs the current revision. It does not reopen
the record for automatic updates.

Forgetting a fact also clears the summary because it may paraphrase
that fact. The write-up checks protected IDs, names, aliases and literal
copies of removed facts. A paraphrase under an unrelated identity can
escape those checks. The protection log stays out of the write-up prompt.
Git history and the log still retain data after a forget.

Run `npm test -- --maxWorkers=2` for offline coverage, including store
rollback, competing writes, SDK permissions and the MCP transport.

## Operational notes

- See [enrolled Android phones](android/README.md) for opt-in device identity,
  Hey Google arbitration and restricted phone access. In that mode expose
  only the dedicated phone listener through the tailnet.

- The general chat API trusts its local callers and mentatd refuses a non-loopback
  bind unless `MENTAT_ALLOW_NON_LOOPBACK` is set. Expose it over a tailnet
  (`tailscale serve`), never the open internet.
- Permission policy is the in-process `canUseTool` callback (`src/policy.ts`);
  the shipped default allows everything and logs one structured line per
  decision. Tool-call identity context comes from each turn's `meta` — bound
  per turn, never cached on the session.
- Child sessions are isolated: no user settings, no skills, explicit MCP config
  only, allowlisted env. `MENTAT_CLAUDE_BIN` is required — there is deliberately
  no PATH fallback and no SDK auto-download; the deploy pins both the npm SDK
  version (exact in package.json) and the claude binary.
- Session child processes expire after `MENTAT_SESSION_TTL` idle (default 15m);
  conversations survive expiry and daemon restarts via the persisted resume map.
- Session recordings (`MENTAT_RECORD_DIR`) grow without bound — the daemon never
  prunes them. The operator owns retention (tmpfiles.d age rule at deploy).

## CI

Every push runs lint and the offline test suite. Live smoke is manual (above).
