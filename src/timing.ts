// Per-turn timing: the marks a turn reaches, as millisecond offsets from the
// request's arrival, logged once when the turn ends. It observes the raw SDK
// messages streamTurn reads through its own shapes, so translate.ts and the
// wire format stay unchanged.

import { performance } from 'node:perf_hooks';

import { z } from 'zod';

import { isReservedHouseSession } from './house-session.ts';
import type { TurnHistory } from './turn-history.ts';
import type { Turn } from './backend.ts';

/** The default clock: monotonic, so offsets never run backwards with wall time. */
export function monotonicClock(): number {
  return performance.now();
}

/** Where the turn's session came from. */
type Origin = 'spawned' | 'prepared' | 'live';

const typeSchema = z.looseObject({ type: z.string() });

const initSchema = z.looseObject({
  subtype: z.literal('init'),
  mcp_servers: z.array(z.looseObject({ name: z.string(), status: z.string() })).optional(),
});

const streamEventSchema = z.looseObject({
  event: z.looseObject({
    type: z.string(),
    delta: z.looseObject({ type: z.string() }).optional(),
  }),
});

const contentMessageSchema = z.looseObject({
  message: z.looseObject({ content: z.array(z.unknown()) }),
});

const toolUseSchema = z.looseObject({
  type: z.literal('tool_use'),
  id: z.string(),
  name: z.string(),
});

const toolResultSchema = z.looseObject({
  type: z.literal('tool_result'),
  tool_use_id: z.string(),
});

const resultSchema = z.looseObject({
  duration_ms: z.number().optional(),
  duration_api_ms: z.number().optional(),
  num_turns: z.number().optional(),
});

interface ToolCall {
  name: string;
  startMs: number;
  endMs?: number;
}

interface McpServer {
  name: string;
  status: string;
}

function toolFields(call: ToolCall): Record<string, unknown> {
  const fields: Record<string, unknown> = { name: call.name, start_ms: call.startMs };
  if (call.endMs !== undefined) {
    fields.end_ms = call.endMs;
    fields.duration_ms = call.endMs - call.startMs;
  }
  return fields;
}

/**
 * One turn's timing record. Built at the request's arrival; the backend marks
 * readiness and origin, the stream feeds every message read, and summary
 * renders the log fields once the turn has ended.
 */
export class TurnTiming {
  private readonly now: () => number;
  history: TurnHistory | undefined;
  private readonly arrival: number;
  private readonly sessionId: string;
  private readonly surface: string;
  private origin: Origin | undefined;
  private readyMs: number | undefined;
  private firstMessageMs: number | undefined;
  private readonly modelRequestMs: number[] = [];
  private readonly toolCalls = new Map<string, ToolCall>();
  private firstTextMs: number | undefined;
  private doneMs: number | undefined;
  private sdkResult: z.infer<typeof resultSchema> = {};
  private mcpServers: McpServer[] | undefined;

  constructor(now: () => number, turn: Turn) {
    this.now = now;
    this.arrival = now();
    this.sessionId = turn.sessionId;
    this.surface = turn.meta?.surface ?? '';
  }

  private elapsed(): number {
    return Math.round(this.now() - this.arrival);
  }

  setOrigin(origin: Origin): void {
    this.origin = origin;
  }

  /** The backend holds a session and the turn slot for this turn. */
  markReady(): void {
    this.readyMs = this.elapsed();
  }

  markLocal(): void {
    this.doneMs = this.elapsed();
  }

  /** Feeds one raw SDK message, as streamTurn reads it. */
  observe(message: unknown): void {
    const at = this.elapsed();
    this.firstMessageMs ??= at;
    const typed = typeSchema.safeParse(message);
    if (!typed.success) {
      return;
    }
    switch (typed.data.type) {
      case 'stream_event':
        this.observeStreamEvent(message, at);
        break;
      case 'system':
        this.observeSystem(message);
        break;
      case 'assistant':
        this.observeAssistant(message, at);
        break;
      case 'user':
        this.observeUser(message, at);
        break;
      case 'result':
        this.observeResult(message, at);
        break;
      default:
        break;
    }
  }

  private observeStreamEvent(message: unknown, at: number): void {
    const parsed = streamEventSchema.safeParse(message);
    if (!parsed.success) {
      return;
    }
    const { event } = parsed.data;
    if (event.type === 'message_start') {
      this.modelRequestMs.push(at);
    } else if (event.type === 'content_block_delta' && event.delta?.type === 'text_delta') {
      this.firstTextMs ??= at;
    }
  }

  private observeSystem(message: unknown): void {
    const parsed = initSchema.safeParse(message);
    if (parsed.success) {
      this.mcpServers = (parsed.data.mcp_servers ?? []).map(({ name, status }) => ({ name, status }));
    }
  }

  private observeAssistant(message: unknown, at: number): void {
    const parsed = contentMessageSchema.safeParse(message);
    if (!parsed.success) {
      return;
    }
    for (const block of parsed.data.message.content) {
      const toolUse = toolUseSchema.safeParse(block);
      if (toolUse.success && !this.toolCalls.has(toolUse.data.id)) {
        this.toolCalls.set(toolUse.data.id, { name: toolUse.data.name, startMs: at });
      }
    }
  }

  private observeUser(message: unknown, at: number): void {
    const parsed = contentMessageSchema.safeParse(message);
    if (!parsed.success) {
      return;
    }
    for (const block of parsed.data.message.content) {
      const toolResult = toolResultSchema.safeParse(block);
      const call = toolResult.success ? this.toolCalls.get(toolResult.data.tool_use_id) : undefined;
      if (call !== undefined && call.endMs === undefined) {
        call.endMs = at;
      }
    }
  }

  private observeResult(message: unknown, at: number): void {
    this.doneMs = at;
    const parsed = resultSchema.safeParse(message);
    if (parsed.success) {
      this.sdkResult = parsed.data;
    }
  }

  /**
   * The turn's log fields. A failure text makes the outcome 'error'; otherwise
   * a reached result makes it 'done', and a turn the consumer left is 'abandoned'.
   * Marks the turn did not reach are omitted.
   */
  summary(failure?: string): Record<string, unknown> {
    let outcome = 'abandoned';
    if (failure !== undefined) {
      outcome = 'error';
    } else if (this.doneMs !== undefined) {
      outcome = 'done';
    }
    const fields: Record<string, unknown> = { session_id: this.sessionId, surface: this.surface };
    if (this.origin !== undefined) {
      fields.origin = this.origin;
    }
    fields.outcome = outcome;
    const trial = isReservedHouseSession(this.sessionId);
    if (!trial && failure !== undefined) {
      fields.error = failure;
    }
    if (this.readyMs !== undefined) {
      fields.session_ready_ms = this.readyMs;
    }
    if (this.firstMessageMs !== undefined) {
      fields.first_sdk_message_ms = this.firstMessageMs;
    }
    if (this.modelRequestMs.length > 0) {
      fields.model_requests = this.modelRequestMs.length;
      fields.model_request_ms = [...this.modelRequestMs];
    }
    if (!trial && this.toolCalls.size > 0) {
      fields.tools = [...this.toolCalls.values()].map(toolFields);
    }
    if (this.firstTextMs !== undefined) {
      fields.first_text_delta_ms = this.firstTextMs;
    }
    if (this.doneMs !== undefined) {
      fields.done_ms = this.doneMs;
    }
    if (this.sdkResult.duration_ms !== undefined) {
      fields.duration_ms = this.sdkResult.duration_ms;
    }
    if (this.sdkResult.duration_api_ms !== undefined) {
      fields.duration_api_ms = this.sdkResult.duration_api_ms;
    }
    if (this.sdkResult.num_turns !== undefined) {
      fields.num_turns = this.sdkResult.num_turns;
    }
    // Only a session spawned for or prepared before this turn read its init here.
    if (
      !trial && this.mcpServers !== undefined &&
      (this.origin === 'spawned' || this.origin === 'prepared')
    ) {
      fields.mcp_servers = this.mcpServers;
    }
    return fields;
  }
}
