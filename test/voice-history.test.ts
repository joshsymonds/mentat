import { once } from 'node:events';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterEach, describe, expect, it, vi } from 'vitest';

import { history, type HistoryEvent, ModelHistory } from '../src/voice-history.ts';

const uuid = 'abcdef01-2345-4678-89ab-cdef01234567';
const session = `voice-android-${uuid}`;
const turn = uuid.replaceAll('-', '');
const model = 'chatgpt/sol-fast';
const socketEnv = 'MENTAT_HISTORY_SOCKET';
const base = { session, event: 'voice.question' };

afterEach(() => {
  vi.unstubAllEnvs();
});

// Each synchronous burst is one batch. The collector reads through EOF and
// never writes a reply. Decode only after concatenation, even for split UTF-8.
async function capture(send: () => void): Promise<HistoryEvent[]> {
  const dir = mkdtempSync(join(tmpdir(), 'history-'));
  const path = join(dir, 'socket');
  const server = createServer();
  try {
    server.listen(path);
    await once(server, 'listening');
    vi.stubEnv(socketEnv, path);
    const bytes = await new Promise<Buffer>((resolve, reject) => {
      const timeout = setTimeout(() => { reject(new Error('missing history batch')); }, 2000);
      server.once('connection', socket => {
        const chunks: Buffer[] = [];
        socket.on('data', (chunk: Buffer) => chunks.push(chunk));
        socket.once('error', reject);
        socket.once('end', () => {
          clearTimeout(timeout);
          resolve(Buffer.concat(chunks));
        });
      });
      send();
    });
    expect(bytes.at(-1)).toBe(10);
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes).slice(0, -1).split('\n').map(line => {
      expect(Buffer.byteLength(line) + 1).toBeLessThanOrEqual(262_144);
      const { at, ...entry } = JSON.parse(line) as HistoryEvent & { at: string };
      expect(at).toMatch(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/);
      expect(new Date(at).toISOString()).toBe(at);
      return entry;
    });
  } finally {
    server.close();
    rmSync(dir, { recursive: true, force: true });
  }
}

describe('history', () => {
  it('sends only wire fields, preserving exact words, whitespace and flat metrics', async () => {
    const entry = {
      ...base, turn, text: ' \t“Déjà”\r\n雪 🐦 e\u0301  ', tool: 'mcp__phone__dial', model,
      outcome: 'local_route', language: 'en-US', device: 'assist_satellite.kitchen',
      claim: uuid, index: 0, ms: 1.25, metrics: { cache_hit: false, input_tokens: 0 },
    };
    const extra = { ...entry, at: 'caller time', auth: 'private', toJSON: () => ({ secret: true }) };
    const others = [`voice-house-v1-${uuid}`, 'ha-01Opaque_2', `wake-${uuid}`]
      .map(session => ({ session, turn: uuid, event: 'wake.claim_result' }));
    expect(await capture(() => {
      history(extra);
      for (const item of others) history(item);
    })).toEqual([entry, ...others]);
  });

  it('drops malformed entries, including invalid optional fields, without interrupting later writes', async () => {
    const bad = [
      { session: 'chat' }, { session: 'ha-' }, { session: 'voice-android-bad' },
      { session: 'ha-unsafe\n' }, { event: 'wrong.Name' }, { event: 'bad..event' },
      { turn: 'arbitrary' }, { claim: turn }, { device: '../kitchen' }, { outcome: 'long reason' },
      { tool: 'name(args)' }, { index: -1 }, { ms: Infinity }, { metrics: { nan: NaN } },
      { metrics: { camelCase: true } }, { metrics: { nested: { secret: true } } },
      { text: { toJSON: () => 'private' } },
    ];
    expect(await capture(() => {
      for (const fields of bad) history({ ...base, ...fields } as HistoryEvent);
      history(base);
    })).toEqual([base]);
  });

  it('includes the LF and JSON escaping in the UTF-8 limit and never truncates', async () => {
    const overhead = Buffer.byteLength(JSON.stringify({ ...base, at: new Date().toISOString(), text: '' })) + 1;
    const sample = '🧭\n';
    const text = sample + ' '.repeat(262_144 - overhead - 6);
    expect(await capture(() => {
      history({ ...base, text: text + 'x' });
      history({ ...base, text: '🧭'.repeat(70_000) });
      history({ ...base, text });
    })).toEqual([{ ...base, text }]);
  });

  it('bounds the queue even before the event loop can drain it', async () => {
    const burst = await capture(() => {
      for (let index = 0; index < 500; index++) history({ ...base, index });
    });
    expect(burst).toHaveLength(256);
    expect(burst.at(-1)?.index).toBe(255);
  });

  it('does no observation or serialization when disabled', () => {
    vi.stubEnv(socketEnv, undefined);
    const read = vi.fn(() => session);
    const entry = { ...base, get session() { return read(); }, get type() { return read(); } };
    history(entry);
    const observer = new ModelHistory(session, turn, model);
    observer.observe(entry);
    observer.finish();
    expect(read).not.toHaveBeenCalled();
  });

  it('discards failed writes without replaying them to the next connection', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'absent-'));
    try {
      vi.stubEnv(socketEnv, join(dir, 'missing'));
      history({ ...base, text: 'lost' });
      expect(await capture(() => { history(base); })).toEqual([base]);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe('ModelHistory', () => {
  it('replays a recorded SDK turn twice, accounting once per message and ignoring the result total', async () => {
    const lines = readFileSync('test/fixtures/turn-with-tool.jsonl', 'utf8').trimEnd().split('\n');
    const entries = await capture(() => {
      const observer = new ModelHistory(session, turn, model);
      for (const line of [...lines, ...lines]) observer.observe(JSON.parse(line));
      observer.finish();
    });
    const actual = 'claude-haiku-4-5-20251001';
    const fields = { session, turn, model: actual };
    const byEvent = (name: string) => entries.filter(item => item.event === name);
    expect(byEvent('model.invocation')).toEqual([1121, 1298, 1052].map((ms, i) => ({
      ...fields, event: 'model.invocation', index: i + 1, metrics: { ttft_ms: ms },
    })));
    expect(byEvent('model.tool')).toEqual(['ToolSearch', 'mcp__memory__memory_save'].map((tool, i) => ({
      ...fields, index: i + 1, event: 'model.tool', tool,
    })));
    expect(byEvent('model.response')).toEqual([{
      ...fields, index: 3, event: 'model.response',
      text: "I've saved the number 7341 under the key 'fixture' for future reference.",
    }]);
    expect(byEvent('model.usage')).toEqual([
      [174, 795, 10919], [116, 237, 11714], [94, 130, 11951],
    ].map(([output, creation, read], i) => ({
      ...fields, event: 'model.usage', index: i + 1,
      metrics: {
        input_tokens: 10, output_tokens: output, cache_creation_input_tokens: creation,
        cache_read_input_tokens: read, ephemeral_5m_input_tokens: 0, ephemeral_1h_input_tokens: creation,
      },
    })));
    expect(byEvent('model.quota')).toEqual([{
      session, turn, model, event: 'model.quota', outcome: 'allowed',
      metrics: {
        resets_at: 1781142000, rate_limit_type_five_hour: true, overage_status_rejected: true,
        overage_disabled_reason_org_level_disabled: true, is_using_overage: false,
      },
    }]);
    expect(entries).toHaveLength(10);
  });

  it('joins intermediate text blocks, ignores private data, and flushes an interrupted turn once', async () => {
    const entries = await capture(() => {
      const observer = new ModelHistory(session, turn, model);
      const start = { type: 'stream_event', event: { type: 'message_start', message: { id: 'a' } } };
      const frame = {
        type: 'assistant', uuid: 'first', message: {
          id: 'a', content: [
            { type: 'thinking', text: 'private', thinking: 'private' },
            { type: 'text', text: ' \tI’ll ' }, { type: 'text', text: 'check\n' },
          ],
        },
      };
      for (const input of [
        null, 42, { get type() { throw new Error('malformed'); } },
        { type: 'user', message: { content: 'private' } },
        start, start, frame, frame,
        { ...frame, uuid: 'replay', isReplay: true },
        { ...frame, uuid: 'error', error: 'authentication_failed' },
        { type: 'stream_event', event: { type: 'content_block_delta', delta: { type: 'text_delta', text: 'private' } } },
        { type: 'assistant', uuid: 'second', message: {
          id: 'a', usage: { input_tokens: 20, output_tokens: 1, cost_usd: 0.001, unknown: 4 },
          content: [
            { type: 'text', text: ' again. ' }, { type: 'redacted_thinking', data: 'private' },
            { type: 'tool_use', name: 'lookup', id: 't1', input: { query: 'private' } },
          ],
        } },
        { type: 'stream_event', event: { type: 'message_delta', usage: { output_tokens: 10 } } },
        { type: 'result', total_cost_usd: 99, result: 'private' },
      ]) observer.observe(input);
      observer.finish();
      observer.finish();
      observer.observe(start);
    });
    const fields = { session, turn, model, index: 1 };
    expect(entries).toEqual([
      { ...fields, event: 'model.invocation' },
      { ...fields, event: 'model.response', text: ' \tI’ll check\n again. ' },
      { ...fields, event: 'model.tool', tool: 'lookup' },
      { ...fields, event: 'model.usage', metrics: { input_tokens: 20, output_tokens: 10, cost_usd: 0.001 } },
    ]);
  });

  it('retains only known rate metadata, including zero and false values', async () => {
    const events = await capture(() => {
      const observer = new ModelHistory(session, turn, model);
      observer.observe({ type: 'rate_limit_event', rate_limit_info: {
        status: 'allowed_warning', utilization: 0.85, surpassedThreshold: 0.8, overageResetsAt: 0,
        isUsingOverage: true, overageInUse: false, rateLimitType: 'private',
        overageDisabledReason: 'private', resetsAt: NaN, unknown: 'private',
      } });
      observer.finish();
    });
    expect(events).toEqual([{
      session, turn, model, event: 'model.quota', outcome: 'allowed_warning',
      metrics: {
        utilization: 0.85, surpassed_threshold: 0.8, overage_resets_at: 0,
        is_using_overage: true, overage_in_use: false,
      },
    }]);
  });

  it('keeps final stream usage if the assistant arrives late and does not invent starts', async () => {
    const entries = await capture(() => {
      const observer = new ModelHistory(session, turn, model);
      for (const event of [
        { type: 'message_start', message: { id: 'a' } },
        { type: 'message_delta', usage: { output_tokens: 8 } },
        { type: 'message_stop' },
      ]) observer.observe({ type: 'stream_event', event });
      for (const id of ['a', 'b', 'a']) {
        observer.observe({ type: 'assistant', message: {
          id, content: [{ type: 'text', text: id }], usage: { output_tokens: 2 },
        } });
      }
      observer.finish();
    });
    expect(entries.map(({ event, index, text, metrics }) => [event, index, text, metrics])).toEqual([
      ['model.invocation', 1, undefined, undefined],
      ['model.response', 1, 'a', undefined],
      ['model.usage', 1, undefined, { output_tokens: 8 }],
      ['model.response', 2, 'b', undefined],
      ['model.usage', 2, undefined, { output_tokens: 2 }],
    ]);
  });
});

it('snapshots exact PCM at enqueue only for bounded claim-matched wake clips', async () => {
  const clip = { event: 'wake.clip', session: 'wake-' + uuid, claim: uuid, device: 'one' };
  const pcm = Buffer.alloc(96_000, 0x81);
  const expected = pcm.toString('base64');
  expect(await capture(() => {
    history({ ...clip, pcm16le: Buffer.alloc(96002) });
    history({ ...clip, pcm16le: Buffer.alloc(3) });
    history({ ...clip, session, pcm16le: pcm });
    history({ ...base, pcm16le: pcm });
    history({ ...clip, pcm16le: pcm });
    pcm.fill(0);
  })).toEqual([base, { ...clip, pcm16le: expected }]);
});
