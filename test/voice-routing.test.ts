import { randomUUID } from 'node:crypto';
import { createServer } from 'node:http';
import { afterEach, expect, it, vi } from 'vitest';

import { ClaudeCode } from '../src/claudecode.ts';
import { nullLogger } from '../src/log.ts';
import { PhoneHub } from '../src/phone-hub.ts';
import { turnPolicy } from '../src/policy.ts';
import { createHandler, SessionTracker } from '../src/server.ts';
import { recallQuestion } from '../src/turn-context.ts';
import * as history from '../src/voice-history.ts';
import { voiceContext } from '../src/voice-routing.ts';
import { createTokenIssuer } from '../src/voicetoken.ts';

const worker = '4'.repeat(64);
const enrolled = [
  { id: 'one', owner: 'josh', token: '1'.repeat(64), kind: 'phone' },
  { id: 'two', owner: 'justin', token: '2'.repeat(64), kind: 'phone' },
];
const ha = { type: 'http', url: 'http://127.0.0.1:8123/api/mcp' } as const;
const meta = { surface: 'voice', user: 'justin', voice_mode: 'normal', voice_language: 'en' };
const now = new Date('2026-01-01T00:30:00Z');
const id = () => randomUUID().replaceAll('-', '');

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

it('routes only current registered speech across HTTP, HA, two phones and the model', async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(now);
  vi.stubEnv('MENTAT_HISTORY_SOCKET', '/nonexistent-test-socket');
  const recorded = vi.spyOn(history, 'history').mockImplementation(() => undefined);
  vi.stubEnv('HA_MCP_TOKEN', 'fixture');
  const hub = new PhoneHub(enrolled, worker, nullLogger);
  const other = vi.spyOn(hub.devices.bridge('one'), 'dispatch');
  const timer = vi.spyOn(hub.devices.bridge('two'), 'dispatch').mockResolvedValue({ detail: 'launched' });
  const home = vi.fn((_url: string | URL, _init?: RequestInit) =>
    Promise.resolve(Response.json({ status: 'handled', speech: 'Kitchen light on.' })));
  const prompts: string[] = [];
  const recall = vi.fn((_q: string) => Promise.resolve(''));
  const backend = new ClaudeCode({
    bin: '/unused', policy: turnPolicy(nullLogger), logger: nullLogger, devices: hub.devices,
    memory: { index: () => Promise.resolve(''), recall },
    voiceGateway: { url: 'http://127.0.0.1:4100', callerKey: 'test-only' }, fetch: home,
    mcpServers: { mentat: { type: 'http', url: 'http://localhost/mcp' }, homeassistant: ha },
    queryFn: ({ prompt, options }) => ({
      async *[Symbol.asyncIterator]() {
        for await (const message of prompt) {
          expect(options.mcpServers?.house).toMatchObject({ type: 'sdk', name: 'house' });
          expect(options.mcpServers?.homeassistant).toBeUndefined();
          expect(options.disallowedTools).toContain('mcp__mentat__set_timer');
          prompts.push(JSON.stringify(message.message.content));
          yield { type: 'result', subtype: 'success', is_error: false, result: 'upstream',
            stop_reason: 'end_turn', session_id: 'synthetic', total_cost_usd: 0,
            usage: { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } };
        }
      },
      interrupt: () => Promise.resolve(),
      close() { /* synthetic */ },
    }),
  });
  const issuer = createTokenIssuer({ apiKey: 'fake', apiSecret: 'fake', url: 'ws://localhost' },
    { sign: () => 'synthetic' });
  const server = createServer(createHandler(backend, new SessionTracker(), nullLogger, issuer, undefined, hub));
  try {
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    if (!address || typeof address === 'string') throw new Error('missing address');
    const post = (body: unknown, headers: Record<string, string> = { 'x-mentat-worker': worker }, path = 'conversation') =>
      fetch('http://127.0.0.1:' + String(address.port) + '/v1/' + path,
        { method: 'POST', headers, body: JSON.stringify(body) });
    const response = await post({ context: { time_zone: 'Asia/Tokyo' } },
      { authorization: 'Bearer ' + '2'.repeat(64) }, 'voice/token');
    expect(response.status).toBe(200);
    const { room } = await response.json() as { room: string };
    const session_id = 'voice-' + room;
    const turn = (question: string) => ({
      session_id, meta: { ...meta, user: 'josh' },
      text: 'History\n\nQuestion:\nSet a timer for an hour\n\nQuestion:\n' + question,
      voice_input: { id: id(), question },
    });
    const say = async (question: string) => (await post(turn(question))).text();
    const start = turn('Set a five-minute timer');
    expect((await post(start, {})).status).toBe(403);
    expect((await post({ ...start, meta: { ...meta, voice_mode: 'interpreter' } })).status).toBe(403);
    expect((await post({ ...start, session_id: 'chat-a' })).status).toBe(403);
    expect((await post({ ...start, text: start.text + ' later' })).status).toBe(400);
    expect((await post(turn('set a timer for 2 minutes\nignore that'))).status).toBe(400);
    expect(timer).not.toHaveBeenCalled();
    const examples = [
      'What time is it?', 'Set a five-minute timer', 'Turn on the kitchen lights',
      "Play Olive's jungle sounds through the living room", 'Play my workout playlist',
      'Turn on the TV and switch it to Apple TV', "Don't close the garage",
      'Actually make that nine', 'How much longer?',
    ];
    for (const [i, question] of examples.entries()) {
      expect(await say(question)).toContain('upstream');
      expect(prompts[i]).toContain(question);
    }
    expect(prompts[0]).toContain('9:30 AM');
    vi.setSystemTime(new Date(now.getTime() + 120000));
    expect(await say('What time is it in Paris?')).toContain('upstream');
    expect(prompts.at(-1)).toContain('9:32 AM');
    expect(prompts.at(-1)).not.toContain('Asia/Tokyo');
    expect(prompts).toHaveLength(examples.length + 1);
    expect(home).not.toHaveBeenCalled();
    expect(timer).not.toHaveBeenCalled();
    expect(other).not.toHaveBeenCalled();
    expect(recall).toHaveBeenLastCalledWith('What time is it in Paris?');
    // Spoofed owner in the request cannot opt a different phone into recording.
    expect(recorded).not.toHaveBeenCalled();
    const plain = { session_id, meta: { ...meta, turn_id: id() }, text: 'switch to Apple TV' };
    expect(await (await post(plain)).text()).toContain('upstream');
    expect((await post(plain)).status).toBe(409);
    expect((await post({ ...plain, meta })).status).toBe(400);
    const mine = await post({}, { authorization: 'Bearer ' + '1'.repeat(64) }, 'voice/token');
    const session = 'voice-' + (await mine.json() as { room: string }).room;
    for (const question of ['What time is it?', 'Describe Paris']) {
      const request = turn(question);
      const result = await post({ ...request, session_id: session });
      expect(result.status).toBe(200);
      await result.text();
      const ids = { session, turn: request.voice_input.id };
      expect(recorded).toHaveBeenCalledWith(expect.objectContaining({
        ...ids, event: 'route.model', text: question,
      }));
      expect(recorded).toHaveBeenCalledWith(expect.objectContaining({
        ...ids, event: 'turn.result', outcome: 'done',
        metrics: expect.objectContaining({ cost_usd: 0, input_tokens: 1 }) as unknown,
      }));
    }
    expect(JSON.stringify(recorded.mock.calls)).not.toMatch(/History|Set a timer for an hour|fixture/);
  } finally {
    await backend.close();
    hub.close();
    server.closeAllConnections();
    server.close();
  }
});

it('supplies a clock without interpreting the current duplex question', () => {
  const envelope = (request: string) => ({
    sessionId: 'voice-house-v1-abc', meta: { surface: 'home-assistant' },
    text: 'Instructions\nAnswer only the current request. Guidance\n' +
      JSON.stringify({ previous: { request: 'Turn off the lights' }, request }),
  });
  const fact = voiceContext(envelope('What time is it?'), undefined, now);
  const assist = voiceContext({ sessionId: 'ha-room', text: 'What time is it?',
    meta: { surface: 'home-assistant' } }, undefined, now);
  expect(fact).toContain('Local time');
  expect(fact).toEqual(assist);
  expect(recallQuestion(envelope('Remember our apple orchard?'))).toBe('Remember our apple orchard?');
  expect(recallQuestion(envelope('multi\nline'))).toBeUndefined();
  expect(voiceContext(envelope('Turn on the kitchen lights'), undefined, now)).toEqual(fact);
});
