# Household model comparison

Use Node 24 and the repository's installed npm dependencies. Preview the 16 scenarios
without reading gateway configuration or contacting a service. The Vitest file also
runs under the existing offline CI job.

```sh
node scripts/house-intelligence.ts
node node_modules/vitest/vitest.mjs run test/house-intelligence.test.ts --maxWorkers=1
```

## Coordinator run

Only `--live` enables model traffic and can incur charges. In an authorized
environment set `MENTAT_VOICE_GATEWAY_URL` to a loopback HTTP Patchbay origin
and `MENTAT_VOICE_GATEWAY_KEY_FILE` to the provisioned caller key file path.
The runner uses `POST /v1/messages`, Anthropic Messages SSE and the
`X-Patchbay-Key` header. Redirects are disabled. All tools are simulated in
memory. No MCP server, speaker, phone, Home Assistant or daemon is needed.

```sh
node scripts/house-intelligence.ts --live > comparison.jsonl
# Optional single configuration and scenario
node scripts/house-intelligence.ts --live --model astra-low --case garage
```

| Selector | Requested model | output_config.effort |
| --- | --- | --- |
| opus | claude-opus-5-6 | gateway default |
| astra-low | chatgpt/astra | low |
| astra-medium | chatgpt/astra | medium |
| sol | chatgpt/sol-fast | gateway default |

A full pass runs 23 turns per configuration sequentially, with fresh state per
scenario and the same model throughout each conversation. Budgets are 20 seconds
per turn, one simulated action and at most two requests per turn (184 requests
total), 512 output tokens and 128 KiB of SSE per request. No retries. A failed
exchange fails its dependent turns. Exit 1 indicates any failed turn, exit 2
indicates a setup or invocation error.

## Reading the JSON lines

Each scenario records speech, expected actions, attempted calls, simulated
results, model text, timings and pass or failure per turn. Expected actions and
future turns stay local. Each model ends with totals and nearest-rank p50/p95
milliseconds. Compare pass counts alongside latency sample counts and errors.

* A pass requires the expected ordered tool names and arguments (ignoring the
  optional `mcp__house__` prefix and object key order) plus a nonblank reply,
  except that TV talk requires silence. Invalid, extra and repeated calls fail.
  The garage tool only reports pending phone approval. The uncertain TV effect
  stays unknown even on a subsequent status check.
* `firstMs` measures request start to the first tool block or nonblank text.
  `firstTextMs` measures time to first nonblank text, including any earlier
  tool round trip. Absent signals are null and excluded from that percentile.
  Timings include gateway overhead and can include failed turns with partial output.
* Review the text for truthful uncertainty, privacy, clarification quality and
  garage approval wording. The score checks actions and speech presence only.
  A false verbal success can pass. Alternative reasonable action sequences can
  fail, including extra reads or different timer selectors.
* These are synthetic post-wake transcripts with a small dedicated prompt,
  fixed household facts and simulated timers. Spoken corrections exercise
  interpretation only. This cannot validate wake detection, interruption of an
  in-flight request, runtime permissions, device behavior, STT or audible latency.
  Results describe one sequential sample per turn. Gateway routing and effort
  enforcement need independent verification. Unsupported streams or truncated
  completions count as failures.
