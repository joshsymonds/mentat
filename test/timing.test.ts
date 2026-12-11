import { readFileSync } from 'node:fs';

import type { Options } from '@anthropic-ai/claude-agent-sdk';
import { describe, expect, it } from 'vitest';

import { AtCapacityError, type Event } from '../src/backend.ts';
import { ClaudeCode, type ClaudeCodeConfig, type QueryFn } from '../src/claudecode.ts';
import { nullLogger, type Logger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';

// Recorded-stream replay uses test/fixtures/turn-with-tool.jsonl; the other
// messages are minimal shapes for the lifecycle paths around it.

const CHAT = { surface: 'chat', user: 'josh' };
const HOUSE = { surface: 'home-assistant', user: 'josh' };

/** A fake clock: each message the consumer reads advances it one millisecond. */
function readClock(): { now: () => number; advance: () => void } {
  let ms = 0;
  return {
    now: () => ms,
    advance: () => {
      ms += 1;
    },
  };
}

/** What one child emits for one user turn. `died` ends the stream after the messages. */
interface Reply {
  messages: unknown[];
  died?: boolean;
}

/**
 * A QueryFn whose child answers each user message read from the prompt with the
 * reply script gives, advancing the clock as each message is read.
 */
function scriptedQuery(
  clock: { advance: () => void },
  script: (childIndex: number, turnIndex: number) => Reply,
): { fn: QueryFn; children: Options[] } {
  const children: Options[] = [];
  const fn: QueryFn = ({ prompt, options }) => {
    const childIndex = children.push(options) - 1;
    async function* messages(): AsyncGenerator {
      let turn = 0;
      for await (const _user of prompt) {
        const step = script(childIndex, turn);
        turn += 1;
        for (const message of step.messages) {
          clock.advance();
          yield message;
        }
        if (step.died === true) {
          return;
        }
      }
    }
    const iterable = messages();
    return {
      [Symbol.asyncIterator]: () => iterable,
      interrupt: () => Promise.resolve(),
      close: () => undefined,
    };
  };
  return { fn, children };
}

function captureLogger(): { logger: Logger; timingLines: () => Record<string, unknown>[] } {
  const lines: { message: string; fields: Record<string, unknown> }[] = [];
  const logger: Logger = {
    ...nullLogger,
    info: (message, fields) => {
      lines.push({ message, fields: fields ?? {} });
    },
  };
  return {
    logger,
    timingLines: () => lines.filter((line) => line.message === 'turn timing').map((line) => line.fields),
  };
}

function backendWith(
  queryFn: QueryFn,
  clock: { now: () => number },
  logger: Logger,
  overrides: Partial<ClaudeCodeConfig> = {},
): ClaudeCode {
  return new ClaudeCode({
    bin: '/pinned/claude',
    policy: turnPolicy(nullLogger),
    logger,
    queryFn,
    now: clock.now,
    ...overrides,
  });
}

async function collect(events: AsyncIterable<Event>): Promise<Event[]> {
  const out: Event[] = [];
  for await (const event of events) {
    out.push(event);
  }
  return out;
}

function systemInit(): unknown {
  return {
    type: 'system',
    subtype: 'init',
    mcp_servers: [{ name: 'memory', status: 'connected' }],
  };
}

function messageStart(): unknown {
  return { type: 'stream_event', event: { type: 'message_start' } };
}

function textDelta(text: string): unknown {
  return {
    type: 'stream_event',
    event: { type: 'content_block_delta', delta: { type: 'text_delta', text } },
  };
}

function resultMsg(sessionUuid: string): unknown {
  return {
    type: 'result',
    subtype: 'success',
    is_error: false,
    result: 'synthetic reply',
    stop_reason: 'end_turn',
    session_id: sessionUuid,
    total_cost_usd: 0.01,
    usage: {
      input_tokens: 1,
      output_tokens: 2,
      cache_read_input_tokens: 0,
      cache_creation_input_tokens: 0,
    },
  };
}

const recorded = readFileSync('test/fixtures/turn-with-tool.jsonl', 'utf8')
  .trimEnd()
  .split('\n')
  .map((line) => JSON.parse(line) as unknown);

describe('ClaudeCode turn timing', () => {
  it('timing: a spawned turn replaying the recorded tool turn logs its marks, tools and MCP statuses', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    const child = scriptedQuery(clock, () => ({ messages: recorded }));
    const backend = backendWith(child.fn, clock, logger);

    await collect(await backend.converse({ sessionId: 'chat-1', text: 'synthetic line', meta: CHAT }));

    expect(timingLines()).toStrictEqual([
      {
        session_id: 'chat-1',
        surface: 'chat',
        origin: 'spawned',
        outcome: 'done',
        session_ready_ms: 0,
        first_sdk_message_ms: 1,
        model_requests: 3,
        model_request_ms: [3, 28, 49],
        tools: [
          { name: 'ToolSearch', start_ms: 22, end_ms: 24, duration_ms: 2 },
          { name: 'mcp__memory__memory_save', start_ms: 43, end_ms: 46, duration_ms: 3 },
        ],
        first_text_delta_ms: 64,
        done_ms: 70,
        duration_ms: 5331,
        duration_api_ms: 6623,
        num_turns: 3,
        mcp_servers: [{ name: 'memory', status: 'connected' }],
      },
    ]);
    await backend.close();
  });

  it('timing: a second turn on the live session is labelled live and carries no MCP statuses', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    // Both turns stream an init, so the live turn's lack of statuses is the
    // origin rule at work, not an absent message.
    const child = scriptedQuery(clock, () => ({
      messages: [systemInit(), messageStart(), textDelta('synthetic reply'), resultMsg('cli-1')],
    }));
    const backend = backendWith(child.fn, clock, logger);

    await collect(await backend.converse({ sessionId: 'chat-1', text: 'first', meta: CHAT }));
    await collect(await backend.converse({ sessionId: 'chat-1', text: 'second', meta: CHAT }));

    const [first, second] = timingLines();
    expect(first).toHaveProperty('origin', 'spawned');
    expect(first).toHaveProperty('mcp_servers');
    // The second turn arrives at clock 4, after the first turn's four messages.
    expect(second).toStrictEqual({
      session_id: 'chat-1',
      surface: 'chat',
      origin: 'live',
      outcome: 'done',
      session_ready_ms: 0,
      first_sdk_message_ms: 1,
      model_requests: 1,
      model_request_ms: [2],
      first_text_delta_ms: 3,
      done_ms: 4,
    });
    expect(child.children).toHaveLength(1);
    await backend.close();
  });

  it('timing: a home-assistant turn adopting a prepared session is labelled prepared and carries its MCP statuses', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    const child = scriptedQuery(clock, () => ({
      messages: [systemInit(), messageStart(), resultMsg('cli-1')],
    }));
    const backend = backendWith(child.fn, clock, logger);

    await backend.prepare({ meta: HOUSE, effort: 'low' });
    await collect(await backend.converse({
      sessionId: 'ha-1', text: 'synthetic lights line', meta: HOUSE, effort: 'low',
    }));

    expect(child.children).toHaveLength(1);
    expect(timingLines()).toHaveLength(1);
    expect(timingLines()[0]).toMatchObject({
      session_id: 'ha-1',
      surface: 'home-assistant',
      origin: 'prepared',
      outcome: 'done',
      mcp_servers: [{ name: 'memory', status: 'connected' }],
    });
    await backend.close();
  });

  it('timing: a child that dies mid-turn logs one line with outcome error', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    const child = scriptedQuery(clock, () => ({
      messages: [systemInit(), messageStart()],
      died: true,
    }));
    const backend = backendWith(child.fn, clock, logger);

    await expect(collect(await backend.converse({
      sessionId: 'chat-1', text: 'synthetic line', meta: CHAT,
    }))).rejects.toThrow('session ended mid-turn');

    expect(timingLines()).toStrictEqual([
      {
        session_id: 'chat-1',
        surface: 'chat',
        origin: 'spawned',
        outcome: 'error',
        error: 'Error: claudecode: session ended mid-turn',
        session_ready_ms: 0,
        first_sdk_message_ms: 1,
        model_requests: 1,
        model_request_ms: [2],
        mcp_servers: [{ name: 'memory', status: 'connected' }],
      },
    ]);
    await backend.close();
  });

  it('timing: a child that dies between turns is respawned, and the replayed turn logs one line with origin spawned', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    const child = scriptedQuery(clock, (childIndex, turnIndex) =>
      childIndex === 0 && turnIndex === 1
        ? { messages: [], died: true }
        : { messages: [messageStart(), textDelta('synthetic reply'), resultMsg('cli-1')] });
    const backend = backendWith(child.fn, clock, logger);

    await collect(await backend.converse({ sessionId: 'chat-1', text: 'first', meta: CHAT }));
    await collect(await backend.converse({ sessionId: 'chat-1', text: 'second', meta: CHAT }));

    expect(child.children).toHaveLength(2);
    const lines = timingLines();
    expect(lines).toHaveLength(2);
    expect(lines[1]).toMatchObject({ origin: 'spawned', outcome: 'done' });
    await backend.close();
  });

  it('timing: a turn refused at session capacity logs one line before the error propagates', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    const child = scriptedQuery(clock, () => ({
      messages: [messageStart(), textDelta('synthetic reply'), resultMsg('cli-1')],
    }));
    const backend = backendWith(child.fn, clock, logger, { maxSessions: 1 });

    await collect(await backend.converse({ sessionId: 'chat-1', text: 'first', meta: CHAT }));
    await expect(backend.converse({ sessionId: 'chat-2', text: 'second', meta: CHAT })).rejects.toThrow(
      AtCapacityError,
    );

    expect(timingLines()[1]).toStrictEqual({
      session_id: 'chat-2',
      surface: 'chat',
      outcome: 'error',
      error: 'AtCapacityError: backend: at session capacity',
    });
    await backend.close();
  });

  it('timing: a consumer that leaves mid-turn logs an abandoned line with only the marks reached', async () => {
    const clock = readClock();
    const { logger, timingLines } = captureLogger();
    const child = scriptedQuery(clock, () => ({ messages: recorded }));
    const backend = backendWith(child.fn, clock, logger);

    const events = await backend.converse({ sessionId: 'chat-1', text: 'synthetic line', meta: CHAT });
    for await (const event of events) {
      if (event.kind === 'toolStart') {
        break;
      }
    }

    const [line] = timingLines();
    expect(line).toMatchObject({ session_id: 'chat-1', outcome: 'abandoned' });
    expect(line?.tools).toStrictEqual([{ name: 'ToolSearch', start_ms: 22 }]);
    expect(line).not.toHaveProperty('done_ms');
    expect(line).not.toHaveProperty('duration_ms');
    await backend.close();
  });
});
