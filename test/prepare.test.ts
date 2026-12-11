import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import type { Options, SDKUserMessage } from '@anthropic-ai/claude-agent-sdk';
import { describe, expect, it, vi } from 'vitest';

import type { Effort, Event } from '../src/backend.ts';
import { ClaudeCode, type ClaudeCodeConfig, type QueryFn } from '../src/claudecode.ts';
import { nullLogger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';

const HOUSE = { surface: 'home-assistant', user: 'josh' };
const CHAT = { surface: 'chat', user: 'josh' };

function resultMsg(sessionUuid: string, text: string): unknown {
  return {
    type: 'result',
    subtype: 'success',
    is_error: false,
    result: text,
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

/** One spawned child: its SDK options, the prompts it has read, and whether its prompt ended. */
interface Child {
  options: Options;
  inputs: SDKUserMessage[];
  /** The prompt ended: the session was closed. */
  closed: boolean;
}

interface FakeChildren {
  fn: QueryFn;
  children: Child[];
}

/**
 * A QueryFn whose child reads each prompt input as it arrives, so a close is
 * observable even when no turn ever pulls the child's output. Each input is
 * answered with the batch reply(childIndex, turnIndex) gives.
 */
function fakeChildren(
  reply: (childIndex: number, turnIndex: number) => unknown[] = () => [
    resultMsg('synthetic-cli-uuid', 'synthetic reply'),
  ],
): FakeChildren {
  const children: Child[] = [];
  const fn: QueryFn = ({ prompt, options }) => {
    const child: Child = { options, inputs: [], closed: false };
    const childIndex = children.push(child) - 1;
    const batches: unknown[][] = [];
    let wake: (() => void) | undefined;
    const notify = (): void => {
      wake?.();
      wake = undefined;
    };
    void (async () => {
      for await (const input of prompt) {
        child.inputs.push(input);
        batches.push(reply(childIndex, child.inputs.length - 1));
        notify();
      }
      child.closed = true;
      notify();
    })();
    async function* messages(): AsyncGenerator {
      for (;;) {
        const batch = batches.shift();
        if (batch !== undefined) {
          yield* batch;
          continue;
        }
        if (child.closed) return;
        await new Promise<void>((resolve) => {
          wake = resolve;
        });
      }
    }
    const iterable = messages();
    return {
      [Symbol.asyncIterator]: () => iterable[Symbol.asyncIterator](),
      interrupt: () => Promise.resolve(),
      close: () => undefined,
    };
  };
  return { fn, children };
}

function prepareBackend(overrides: Partial<ClaudeCodeConfig> = {}): ClaudeCode {
  return new ClaudeCode({
    bin: '/pinned/claude',
    policy: turnPolicy(nullLogger),
    logger: nullLogger,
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

describe('ClaudeCode prepare', () => {
  it('prepare spawns one house session, and a second prepare is a no-op', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn });
    await backend.prepare({ meta: HOUSE, effort: 'low' });
    expect(fake.children).toHaveLength(1);
    await backend.prepare({ meta: HOUSE, effort: 'low' });
    expect(fake.children).toHaveLength(1);
    await backend.close();
  });

  it('prepare spawns through the spawn path, so the house surface line reaches the system prompt', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn, systemPrompt: 'synthetic prompt' });
    await backend.prepare({ meta: HOUSE });
    expect(fake.children[0]?.options.systemPrompt).toContain(
      'Session surface: home-assistant (user: josh)',
    );
    await backend.close();
  });

  it('prepare refuses a non-house surface and spawns nothing', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn });
    await expect(backend.prepare({ meta: { surface: 'voice' } })).rejects.toThrow(
      'prepare requires the home-assistant surface',
    );
    expect(fake.children).toHaveLength(0);
  });

  it('prepare: a home-assistant turn adopts the prepared session with no second spawn', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn });
    await backend.prepare({ meta: HOUSE, effort: 'low' });
    const events = await collect(await backend.converse({
      sessionId: 'ha-1', text: 'synthetic lights line', meta: HOUSE, effort: 'low',
    }));
    expect(fake.children).toHaveLength(1);
    expect(fake.children[0]?.inputs).toHaveLength(1);
    expect(JSON.stringify(fake.children[0]?.inputs[0]?.message.content)).toContain('synthetic lights line');
    expect(events.at(-1)?.kind).toBe('done');
    await backend.close();
  });

  it('prepare: a home-assistant turn that arrives while the spawn is in flight adopts it without a second spawn', async () => {
    let releaseIndex: ((index: string) => void) | undefined;
    const indexGate = new Promise<string>((resolve) => {
      releaseIndex = resolve;
    });
    const fake = fakeChildren();
    const backend = prepareBackend({
      queryFn: fake.fn,
      systemPrompt: 'synthetic prompt',
      memory: { index: () => indexGate },
    });
    const preparing = backend.prepare({ meta: HOUSE });
    // The spawn is held on the memory index, so it is still in flight.
    expect(fake.children).toHaveLength(0);
    const streaming = backend.converse({ sessionId: 'ha-1', text: 'synthetic in-flight line', meta: HOUSE });
    releaseIndex?.('synthetic index');
    await preparing;
    const events = await collect(await streaming);
    expect(fake.children).toHaveLength(1);
    expect(fake.children[0]?.inputs).toHaveLength(1);
    expect(events.at(-1)?.kind).toBe('done');
    await backend.close();
  });

  it('prepare: a chat turn spawns its own session and leaves the prepared one unadopted', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn });
    await backend.prepare({ meta: HOUSE });
    await collect(await backend.converse({ sessionId: 'chat-1', text: 'synthetic chat line', meta: CHAT }));
    expect(fake.children).toHaveLength(2);
    expect(fake.children[0]?.inputs).toHaveLength(0);

    await collect(await backend.converse({ sessionId: 'ha-1', text: 'synthetic house line', meta: HOUSE }));
    expect(fake.children).toHaveLength(2);
    expect(fake.children[0]?.inputs).toHaveLength(1);
    await backend.close();
  });

  it('prepare: a home-assistant turn with a resumable ha- id spawns its own session and leaves the prepared one unadopted', async () => {
    const statePath = join(mkdtempSync(join(tmpdir(), 'mentat-prepare-state-')), 'state.json');
    writeFileSync(statePath, JSON.stringify({ 'ha-1': 'prior-cli-uuid' }));
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn, statePath });
    await backend.prepare({ meta: HOUSE });
    await collect(await backend.converse({ sessionId: 'ha-1', text: 'synthetic resumed line', meta: HOUSE }));
    expect(fake.children).toHaveLength(2);
    expect(fake.children[1]?.options.resume).toBe('prior-cli-uuid');
    expect(fake.children[0]?.inputs).toHaveLength(0);
    await backend.close();
  });

  it.each<[string, { effort?: Effort; model?: string }]>([
    ['effort', { effort: 'high' }],
    ['model', { effort: 'low', model: 'claude-sonnet-4-6' }],
    ['effort absent', {}],
  ])('prepare: a house turn that differs in %s spawns its own session and leaves the prepared one unadopted', async (_label, options) => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn });
    await backend.prepare({ meta: HOUSE, effort: 'low' });
    await collect(await backend.converse({
      sessionId: 'ha-1', text: 'synthetic mismatched line', meta: HOUSE, ...options,
    }));
    expect(fake.children).toHaveLength(2);
    expect(fake.children[0]?.inputs).toHaveLength(0);
    await backend.close();
  });

  it('prepare: an unadopted prepared session closes at 60 s with no write-up, and a later house turn spawns its own', async () => {
    vi.useFakeTimers();
    try {
      const fake = fakeChildren();
      const backend = prepareBackend({ queryFn: fake.fn });
      await backend.prepare({ meta: HOUSE, effort: 'low' });
      await vi.advanceTimersByTimeAsync(59_999);
      expect(fake.children[0]?.closed).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(fake.children[0]?.closed).toBe(true);
      expect(fake.children).toHaveLength(1);

      await collect(await backend.converse({ sessionId: 'ha-1', text: 'synthetic late line', meta: HOUSE, effort: 'low' }));
      expect(fake.children).toHaveLength(2);
      await backend.close();
    } finally {
      vi.useRealTimers();
    }
  });

  it('prepare: close() closes an unadopted prepared session', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn });
    await backend.prepare({ meta: HOUSE });
    await backend.close();
    expect(fake.children[0]?.closed).toBe(true);
    expect(fake.children).toHaveLength(1);
  });

  it('prepare: a failed prepared spawn rejects the prepare, and the next house turn spawns as usual', async () => {
    const fake = fakeChildren();
    let spawns = 0;
    const queryFn: QueryFn = (args) => {
      spawns += 1;
      if (spawns === 1) throw new Error('synthetic spawn failure');
      return fake.fn(args);
    };
    const backend = prepareBackend({ queryFn });
    await expect(backend.prepare({ meta: HOUSE })).rejects.toThrow('synthetic spawn failure');
    await collect(await backend.converse({ sessionId: 'ha-1', text: 'synthetic fallback line', meta: HOUSE }));
    expect(spawns).toBe(2);
    expect(fake.children).toHaveLength(1);
    expect(fake.children[0]?.inputs).toHaveLength(1);
    await backend.close();
  });

  it('prepare is a no-op while live sessions are at maxSessions', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn, maxSessions: 1 });
    await collect(await backend.converse({ sessionId: 'chat-1', text: 'synthetic chat line', meta: CHAT }));
    await backend.prepare({ meta: HOUSE });
    expect(fake.children).toHaveLength(1);
    await backend.close();
  });

  it('prepare: a prepared session is not counted against maxSessions for other turns', async () => {
    const fake = fakeChildren();
    const backend = prepareBackend({ queryFn: fake.fn, maxSessions: 1 });
    await backend.prepare({ meta: HOUSE });
    await collect(await backend.converse({ sessionId: 'chat-1', text: 'synthetic chat line', meta: CHAT }));
    expect(fake.children).toHaveLength(2);
    await backend.close();
  });
});
