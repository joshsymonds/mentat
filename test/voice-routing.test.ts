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
import { routeVoice } from '../src/voice-routing.ts';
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
    queryFn: ({ prompt }) => ({
      async *[Symbol.asyncIterator]() {
        for await (const message of prompt) {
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
    const first = await say('What time is it?');
    expect(first).toContain("It's 9:30 AM.");
    expect(first).toContain('"input_tokens":0');
    vi.setSystemTime(new Date(now.getTime() + 120000));
    expect(await say('Tell me the time.')).toContain("It's 9:32 AM.");
    const replay = await Promise.all([post(start), post(start)]);
    expect(replay.map(r => r.status).sort()).toEqual([200, 409]);
    expect((await Promise.all(replay.map(r => r.text()))).join('')).toContain('5 minutes');
    expect(timer).toHaveBeenCalledExactlyOnceWith({ kind: 'timer', seconds: 300 });
    expect(other).not.toHaveBeenCalled();
    const lights = 'Turn on the kitchen lights';
    expect(await say(lights)).toContain('Kitchen light on.');
    expect(home).toHaveBeenCalledExactlyOnceWith('http://127.0.0.1:8123/api/mentat/phone_intent',
      expect.objectContaining({ redirect: 'error', headers: { Authorization: 'Bearer fixture', 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: lights, conversation_id: hub.devices.call(session_id)?.conversationId }) }));
    for (const bad of [new Response('err', { status: 503 }), new Response('x'.repeat(4097)),
      Response.json({ status: 'uncertain' }), Response.json({ status: 'unhandled', speech: 'ambiguous' })]) {
      home.mockResolvedValueOnce(bad);
      expect(await say(lights)).toContain("couldn't confirm");
    }
    home.mockRejectedValueOnce(new Error('sensitive detail'));
    expect(await say(lights)).toContain("couldn't confirm");
    expect(home).toHaveBeenCalledTimes(6);
    expect(prompts).toHaveLength(0);
    expect(recall).not.toHaveBeenCalled();
    home.mockResolvedValueOnce(Response.json({ status: 'unhandled' }));
    expect(await say(lights)).toContain('upstream');
    expect(await say('What time is it in Paris?')).toContain('upstream');
    expect(prompts).toHaveLength(2);
    expect(prompts[1]).toContain('9:32 AM');
    expect(prompts[1]).not.toContain('Asia/Tokyo');
    expect(recall).toHaveBeenLastCalledWith('What time is it in Paris?');
    expect(home).toHaveBeenCalledTimes(7);
    expect(timer).toHaveBeenCalledTimes(1);
    // Spoofed owner in the request cannot opt a different phone into recording.
    expect(recorded).not.toHaveBeenCalled();
    const mine = await post({}, { authorization: 'Bearer ' + '1'.repeat(64) }, 'voice/token');
    const session = 'voice-' + (await mine.json() as { room: string }).room;
    for (const [question, route] of [['What time is it?', 'local'], ['Describe Paris', 'model']] as const) {
      const request = turn(question);
      const result = await post({ ...request, session_id: session });
      expect(result.status).toBe(200);
      await result.text();
      const ids = { session, turn: request.voice_input.id };
      expect(recorded).toHaveBeenCalledWith(expect.objectContaining({
        ...ids, event: 'route.' + route, text: question,
      }));
      expect(recorded).toHaveBeenCalledWith(expect.objectContaining({
        ...ids, event: 'turn.result', outcome: 'done',
        metrics: expect.objectContaining({ cost_usd: 0, input_tokens: route === 'local' ? 0 : 1 }) as unknown,
      }));
    }
    for (const [caller, question] of [
      [session, "Play Olive's Rainforest Mix from the living room."],
      [session_id, "Play Olive’s jungle sounds through the living room"],
      [session_id, "Play Olive's rainforest music"],
    ] as const) {
      home.mockClear().mockResolvedValueOnce(Response.json({ status: 'handled', speech: 'Playing rainforest music.' }));
      const result = await post({ ...turn(question), session_id: caller });
      expect(await result.text()).toContain('Playing rainforest music.');
      expect(home).toHaveBeenCalledExactlyOnceWith('http://127.0.0.1:8123/api/mentat/phone_intent',
        expect.objectContaining({ body: JSON.stringify({
          question, conversation_id: hub.devices.call(caller)?.conversationId,
        }) }));
    }
    for (const [caller, question, resolved] of [
      [session, 'Play my workout playlist through the living room', "Play josh's workout playlist through the living room"],
      [session_id, 'Play my playlist chill on Whole House', "Play justin's playlist chill on Whole House"],
      [session, "Play Justin's chill playlist", "Play Justin's chill playlist"],
    ] as const) {
      home.mockClear().mockResolvedValueOnce(Response.json({ status: 'handled', speech: 'Playing your playlist.' }));
      expect(await (await post({ ...turn(question), session_id: caller })).text()).toContain('Playing your playlist.');
      expect(home).toHaveBeenCalledExactlyOnceWith('http://127.0.0.1:8123/api/mentat/phone_intent',
        expect.objectContaining({ body: JSON.stringify({
          question: resolved, conversation_id: hub.devices.call(caller)?.conversationId,
        }) }));
    }
    home.mockClear();
    for (const words of ["Don't play Olive's jungle sounds through the living room",
      "Play Olive's jungle sounds through the living room and turn on the oven",
      "Play my podcast from yesterday"]) {
      expect(await say(words)).toContain('upstream');
    }
    expect(home).not.toHaveBeenCalled();
    expect(JSON.stringify(recorded.mock.calls)).not.toMatch(/History|Set a timer for an hour|fixture/);
  } finally {
    await backend.close();
    hub.close();
    server.closeAllConnections();
    server.close();
  }
});

it('reads the current duplex question only and never repeats native satellite actions', async () => {
  const home = vi.fn<typeof fetch>();
  const envelope = (request: string) => ({
    sessionId: 'voice-house-v1-abc', meta: { surface: 'home-assistant' },
    text: 'Instructions\nAnswer only the current request. Guidance\n' +
      JSON.stringify({ previous: { request: 'Turn off the lights' }, request }),
  });
  const fact = await routeVoice(envelope('What time is it?'), undefined, ha, home, now);
  const assist = await routeVoice({ sessionId: 'ha-room', text: 'What time is it?',
    meta: { surface: 'home-assistant' } }, undefined, ha, home, now);
  expect(fact.reply).toBeTruthy();
  expect(fact).toEqual(assist);
  expect(recallQuestion(envelope('Remember our apple orchard?'))).toBe('Remember our apple orchard?');
  expect(recallQuestion(envelope('multi\nline'))).toBeUndefined();
  expect(await routeVoice(envelope('Turn on the kitchen lights'), undefined, ha, home, now)).toEqual({});
  expect(home).not.toHaveBeenCalled();
});
