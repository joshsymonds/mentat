import { createConnection } from 'node:net';

type Metrics = Record<string, number | boolean>;

export interface HistoryEvent {
  session: string;
  event: string;
  turn?: string;
  text?: string;
  model?: string;
  tool?: string;
  outcome?: string;
  language?: string;
  device?: string;
  claim?: string;
  index?: number;
  ms?: number;
  metrics?: Metrics;
  pcm16le?: Buffer;
}

const MAX_LINE = 262_144;
const MAX_BATCH = 4 * MAX_LINE;
const uuid = '[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}';
const claimId = new RegExp(`^${uuid}$`);
const turnId = new RegExp(`^(?:${uuid}|[a-f0-9]{32})$`, 'i');
const sessionId = new RegExp(
  `^(?:(?:voice-android-|voice-house-v1-|wake-)${uuid}|ha-[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})$`,
);
const word = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$/;
const eventName = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)*(?:\.[a-z][a-z0-9]*(?:_[a-z0-9]+)*)+$/;
const modelName = /^[A-Za-z0-9][A-Za-z0-9./_:@+-]*$/;
const toolName = /^[A-Za-z0-9_][A-Za-z0-9_.:-]*$/;

function matches(value: unknown, pattern: RegExp, limit = 128): value is string {
  return typeof value === 'string' && value.length <= limit && pattern.test(value);
}

function nonnegative(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

// Never serialize a caller's object, even via a nested toJSON method.
function encode(entry: unknown): Buffer | undefined {
  if (!record(entry)) return;
  const { session, event, turn, text, model, tool, outcome, language, device, claim, index, ms } = entry;
  if (!matches(session, sessionId, 132) || !matches(event, eventName) ||
      (turn !== undefined && !matches(turn, turnId)) ||
      (text !== undefined && (typeof text !== 'string' || text.length > MAX_LINE)) ||
      (model !== undefined && !matches(model, modelName)) ||
      (tool !== undefined && !matches(tool, toolName)) ||
      (outcome !== undefined && !matches(outcome, /^[A-Za-z0-9][A-Za-z0-9_-]*$/, 64)) ||
      (language !== undefined && !matches(language, /^[A-Za-z][A-Za-z0-9_-]*$/, 32)) ||
      (device !== undefined && !matches(device, /^[A-Za-z0-9][A-Za-z0-9_.:-]*$/, 255)) ||
      (claim !== undefined && !matches(claim, claimId)) ||
      (index !== undefined && (!nonnegative(index) || !Number.isSafeInteger(index))) ||
      (ms !== undefined && !nonnegative(ms))) return;

  let metrics: Metrics | undefined;
  const source = entry.metrics;
  if (source !== undefined) {
    if (!record(source)) return;
    metrics = {};
    let count = 0;
    for (const key in source) {
      if (++count > 64 || !Object.hasOwn(source, key) || !matches(key, word, 64)) return;
      const value = source[key];
      if (typeof value !== 'boolean' && !(typeof value === 'number' && Number.isFinite(value))) return;
      metrics[key] = value;
    }
  }
  let pcm16le: string | undefined;
  if (event === 'wake.clip') {
    const pcm = entry.pcm16le;
    if (!Buffer.isBuffer(pcm) || pcm.length < 2 || pcm.length > 96_000 || pcm.length % 2 ||
        !claim || !device || session !== 'wake-' + claim) return;
    pcm16le = pcm.toString('base64');
  }
  const line = JSON.stringify({
    session, event, at: new Date().toISOString(), turn, text, model, tool, outcome,
    language, device, claim, index, ms, metrics, pcm16le,
  }) + '\n';
  return Buffer.byteLength(line) <= MAX_LINE ? Buffer.from(line) : undefined;
}

// One write in flight and one bounded batch waiting. Discard the batch on
// any failure. Never wait for the collector to reply or keep the daemon alive.
let pending: { path: string; lines: Buffer[]; bytes: number } | undefined;
let busy = false;

function flush(): void {
  const batch = pending;
  pending = undefined;
  if (!batch) {
    busy = false;
    return;
  }
  try {
    const socket = createConnection({ path: batch.path });
    socket.unref();
    socket.on('error', () => socket.destroy());
    socket.once('close', flush);
    socket.setTimeout(1000, () => socket.destroy());
    socket.end(Buffer.concat(batch.lines, batch.bytes), () => socket.destroy());
  } catch {
    busy = false;
  }
}

export function history(entry: HistoryEvent): void {
  try {
    const path = process.env.MENTAT_HISTORY_SOCKET;
    if (!path || path.includes('\0') || Buffer.byteLength(path) > 107 ||
        (pending && (pending.path !== path || pending.lines.length >= 256))) return;
    const line = encode(entry);
    if (!line) return;
    pending ??= { path, lines: [], bytes: 0 };
    if (pending.bytes + line.length > MAX_BATCH) return;
    pending.lines.push(line);
    pending.bytes += line.length;
    if (!busy) {
      busy = true;
      queueMicrotask(flush);
    }
  } catch {
    // Telemetry must never fail a turn or log its contents.
  }
}

function copyNumber(metrics: Metrics, key: string, value: unknown): void {
  if (nonnegative(value)) metrics[key] = value;
}

function usage(metrics: Metrics, message: Record<string, unknown>): void {
  copyNumber(metrics, 'cost_usd', message.cost_usd ?? message.costUSD ?? message.costUsd);
  const source = message.usage;
  if (!record(source)) return;
  for (const key of ['input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens']) {
    const value = source[key];
    if (nonnegative(value) && Number.isSafeInteger(value)) metrics[key] = value;
  }
  copyNumber(metrics, 'cost_usd', source.cost_usd ?? source.costUSD ?? source.costUsd);
  const cache = source.cache_creation;
  if (record(cache)) {
    copyNumber(metrics, 'ephemeral_5m_input_tokens', cache.ephemeral_5m_input_tokens);
    copyNumber(metrics, 'ephemeral_1h_input_tokens', cache.ephemeral_1h_input_tokens);
  }
}

function quotaStatus(value: unknown): value is string {
  return value === 'allowed' || value === 'allowed_warning' || value === 'rejected';
}

// SDKRateLimitInfo has several categorical fields. Only known enum values
// become boolean flags, never arbitrary strings from the SDK.
function quota(info: unknown): { outcome: string; metrics: Metrics } | undefined {
  if (!record(info) || !quotaStatus(info.status)) return;
  const metrics: Metrics = {};
  copyNumber(metrics, 'resets_at', info.resetsAt);
  copyNumber(metrics, 'utilization', info.utilization);
  copyNumber(metrics, 'overage_resets_at', info.overageResetsAt);
  copyNumber(metrics, 'surpassed_threshold', info.surpassedThreshold);
  if (typeof info.isUsingOverage === 'boolean') metrics.is_using_overage = info.isUsingOverage;
  if (typeof info.overageInUse === 'boolean') metrics.overage_in_use = info.overageInUse;
  if (quotaStatus(info.overageStatus)) metrics[`overage_status_${info.overageStatus}`] = true;
  const limit = info.rateLimitType;
  if (typeof limit === 'string' &&
      ['five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet', 'overage'].includes(limit)) {
    metrics[`rate_limit_type_${limit}`] = true;
  }
  const reason = info.overageDisabledReason;
  if (typeof reason === 'string' && [
    'overage_not_provisioned', 'org_level_disabled', 'org_level_disabled_until', 'out_of_credits',
    'seat_tier_level_disabled', 'member_level_disabled', 'seat_tier_zero_credit_limit',
    'group_zero_credit_limit', 'member_zero_credit_limit', 'org_service_level_disabled',
    'no_limits_configured', 'fetch_error', 'unknown',
  ].includes(reason)) metrics[`overage_disabled_reason_${reason}`] = true;
  return { outcome: info.status, metrics };
}

interface Invocation {
  fields: { session: string; turn: string; model: string; index: number };
  started: boolean;
  closed: boolean;
  usage: Metrics;
  delta: Metrics;
  fragments: Map<string, string>;
  tools: Map<string, string>;
  oversized: boolean;
}

function id(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 256;
}

/** One instance per turn. The SDK emits assistant frames per content block,
 * with a common message ID but distinct frame UUIDs. Token counts are snapshots,
 * not increments, and the stream's message_delta has the authoritative totals. */
export class ModelHistory {
  private readonly context: { session: string; turn: string; model: string };
  private readonly calls = new Map<string, Invocation>();
  private readonly streams = new Map<string, Invocation>();
  private readonly quotas = new Set<string>();
  private remainingText = 4 * MAX_LINE;
  private remainingBlocks = 1024;
  private finished = false;

  constructor(session: string, turn: string, model: string) {
    this.context = { session, turn, model };
    this.finished = !process.env.MENTAT_HISTORY_SOCKET ||
      !matches(session, sessionId, 132) || !matches(turn, turnId);
  }

  observe(raw: unknown): void {
    try {
      if (this.finished || !record(raw) || raw.isReplay === true || raw.isSynthetic === true) return;
      if (raw.type === 'rate_limit_event') {
        const data = quota(raw.rate_limit_info);
        if (!data || this.quotas.size >= 128) return;
        const key = id(raw.uuid) ? raw.uuid : JSON.stringify(data);
        if (this.quotas.has(key)) return;
        this.quotas.add(key);
        history({ ...this.context, event: 'model.quota', ...data });
      } else if (raw.type === 'assistant' && raw.error === undefined) {
        const message = raw.message;
        if (!record(message) || !Array.isArray(message.content)) return;
        const call = this.invocation(message);
        if (call) this.assistant(call, message, message.content, raw.uuid);
      } else if (raw.type === 'stream_event' && record(raw.event)) {
        const stream = id(raw.parent_tool_use_id) ? raw.parent_tool_use_id : '';
        const event = raw.event;
        if (event.type === 'message_start') {
          const message = event.message;
          if (!record(message)) return;
          const call = this.invocation(message);
          if (!call || call.started) return;
          call.started = true;
          this.streams.set(stream, call);
          usage(call.usage, message);
          history({
            ...call.fields, event: 'model.invocation',
            ...(nonnegative(raw.ttft_ms) && { metrics: { ttft_ms: raw.ttft_ms } }),
          });
        } else if (event.type === 'message_delta' || event.type === 'message_stop') {
          const call = this.streams.get(stream);
          if (!call) return;
          if (event.type === 'message_delta') {
            usage(call.delta, event);
          } else {
            this.streams.delete(stream);
            // Some streams deliver the assistant message after message_stop.
            // Leave the ID open for finish() if we only saw stream frames.
            if (call.fragments.size || call.tools.size) this.close(call);
          }
        }
      }
    } catch {
      // A malformed SDK frame cannot interrupt the response stream.
    }
  }

  finish(): void {
    if (this.finished) return;
    this.finished = true;
    for (const call of this.calls.values()) this.close(call);
    this.calls.clear();
    this.streams.clear();
    this.quotas.clear();
  }

  private invocation(message: Record<string, unknown>): Invocation | undefined {
    if (!id(message.id) || message.model === '<synthetic>' ||
        (message.role !== undefined && message.role !== 'assistant')) return;
    const existing = this.calls.get(message.id);
    if (existing) return existing.closed ? undefined : existing;
    if (this.calls.size >= 128) return;
    const model = matches(message.model, modelName) ? message.model : this.context.model;
    const call: Invocation = {
      fields: { ...this.context, model, index: this.calls.size + 1 },
      started: false, closed: false, oversized: false,
      usage: {}, delta: {}, fragments: new Map(), tools: new Map(),
    };
    this.calls.set(message.id, call);
    return call;
  }

  private assistant(
    call: Invocation, message: Record<string, unknown>, blocks: unknown[], frame: unknown,
  ): void {
    if (id(frame) && call.fragments.has(frame)) return;
    usage(call.usage, message);
    if (blocks.length > this.remainingBlocks) {
      call.oversized = true;
      return;
    }
    this.remainingBlocks -= blocks.length;
    let text = '';
    for (const block of blocks) {
      if (!record(block)) continue;
      if (block.type === 'tool_use' && matches(block.name, toolName) && id(block.id)) {
        call.tools.set(block.id, block.name);
      } else if (block.type === 'text' && typeof block.text === 'string' && !call.oversized) {
        if (block.text.length + text.length > this.remainingText) {
          call.oversized = true;
          continue;
        }
        text += block.text;
      }
    }
    if (!text || call.oversized) return;
    const key = id(frame) ? frame : text;
    if (call.fragments.has(key)) return;
    call.fragments.set(key, text);
    this.remainingText -= text.length;
  }

  private close(call: Invocation): void {
    if (call.closed) return;
    call.closed = true;
    if (!call.oversized && call.fragments.size) {
      history({ ...call.fields, event: 'model.response', text: [...call.fragments.values()].join('') });
    }
    for (const tool of call.tools.values()) history({ ...call.fields, event: 'model.tool', tool });
    const metrics = { ...call.usage, ...call.delta };
    if (Object.keys(metrics).length) history({ ...call.fields, event: 'model.usage', metrics });
    call.fragments.clear();
    call.tools.clear();
  }
}
