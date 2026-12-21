import { checkWake } from '../src/verify-phone.ts';
import { mkdtempSync, rmSync } from 'node:fs';
import { createServer as socketServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { createServer } from 'node:http';
import type { Options } from '@anthropic-ai/claude-agent-sdk';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import type { Transport } from '@modelcontextprotocol/sdk/shared/transport.js';
import { expect, it, vi, onTestFinished } from 'vitest';
import * as voiceHistory from '../src/voice-history.ts';

import { buildOptions, ClaudeCode } from '../src/claudecode.ts';
import { nullLogger } from '../src/log.ts';
import { PhoneBridge } from '../src/phone.ts';
import { loadPhones, PhoneHub, phoneIngress } from '../src/phone-hub.ts';
import { turnPolicy } from '../src/policy.ts';
import { createHandler, SessionTracker } from '../src/server.ts';
import { createTokenIssuer } from '../src/voicetoken.ts';

const devices = [
  { id: 'one', owner: 'josh', token: '1'.repeat(64), kind: 'phone' },
  { id: 'two', owner: 'justin', token: '2'.repeat(64), kind: 'phone' },
  { id: 'desk', owner: 'josh', token: '5'.repeat(64), kind: 'phone', wakeOnly: true },
  { id: 'ha', owner: 'household', token: '3'.repeat(64), kind: 'satellite' },
];
const worker = '4'.repeat(64);
const auth = (digit: string) => ({ authorization: 'Bearer ' + digit.repeat(64) });

const pcm16le = Buffer.concat([Buffer.alloc(96_000, 17), Buffer.alloc(3200, 22)]).toString('base64');

async function fixture(answer = '1') {
  const dir = mkdtempSync(join(tmpdir(), 'verify-'));
  const path = join(dir, 'wake');
  const received: Buffer[] = [];
  const server = socketServer(socket => {
    let data = Buffer.alloc(0);
    socket.on('error', () => socket.destroy());
    socket.on('data', (chunk: Buffer) => {
      data = Buffer.concat([data, chunk]);
      if (data.length >= 4 && data.length === data.readUInt32BE() + 4) {
        received.push(data.subarray(4));
        socket.end(answer);
      }
    });
  });
  await new Promise<void>(resolve => server.listen(path, resolve));
  const hub = new PhoneHub(devices, worker, nullLogger, path);
  onTestFinished(() => {
    hub.close();
    server.close();
    rmSync(dir, { recursive: true, force: true });
  });
  return { hub, received };
}

it('checks both SDK permission paths during a limited phone turn', async () => {
  const options = buildOptions({
    bin: '/unused', logger: nullLogger, policy: turnPolicy(nullLogger), limitedPhone: true,
  }, () => ({ sessionId: 'voice-android-test', meta: { surface: 'voice', user: 'justin' } }));
  const hook = options.hooks?.PreToolUse?.[0]?.hooks[1];
  if (!hook || !options.canUseTool) throw new Error('missing tool checks');
  const signal = new AbortController().signal;
  const invoke = (tool_name: string) => hook({
    hook_event_name: 'PreToolUse', session_id: 'test', transcript_path: '/unused', cwd: '/unused',
    tool_name, tool_input: {}, tool_use_id: 'check',
  }, 'check', { signal });
  for (const name of ['Read', 'Bash', 'mcp__mentat__memory_lookup', 'mcp__mentat__memory_save',
    'mcp__shimmer__calendar', 'mcp__homeassistant__lights', 'mcp__mentat__set_timer']) {
    await expect(options.canUseTool(name, {}, { signal, toolUseID: 'check' })).resolves.toMatchObject({ behavior: 'deny' });
    expect(await invoke(name)).toMatchObject({ hookSpecificOutput: { permissionDecision: 'deny' } });
  }
  for (const name of ['mcp__mentat__memory_read', 'mcp__house__manage_timer', 'mcp__mentat__end_conversation']) {
    expect(await invoke(name)).toEqual({});
    await expect(options.canUseTool(name, {}, { signal, toolUseID: 'check' })).resolves.toMatchObject({ behavior: 'allow' });
  }
});

it('requires a complete configuration with a separate worker key', () => {
  expect(loadPhones({}, nullLogger)).toBeUndefined();
  expect(() => loadPhones({ MENTAT_WORKER_KEY_FILE: '/unused' }, nullLogger)).toThrow('Invalid');
  expect(() => new PhoneHub(devices, '1'.repeat(64), nullLogger)).toThrow('separate');
});

it('selects one listener, binds a single call and routes its tools only to the winning installation', async () => {
  const { hub } = await fixture();
  const optionsSeen: Options[] = [];
  const backend = new ClaudeCode({
    bin: '/unused', policy: turnPolicy(nullLogger), logger: nullLogger, devices: hub.devices,
    systemPrompt: 'Private prompt canary',
    voiceGateway: { url: 'http://127.0.0.1:4100', callerKey: 'test-only' },
    mcpServers: { mentat: { type: 'http', url: 'http://localhost/mcp' },
      shimmer: { type: 'http', url: 'http://localhost/shimmer' } },
    queryFn: ({ prompt, options }) => {
      optionsSeen.push(options);
      return {
        async *[Symbol.asyncIterator]() {
          for await (const _message of prompt) {
            yield { type: 'result', subtype: 'success', is_error: false, result: 'ok',
              stop_reason: 'end_turn', session_id: 'synthetic', total_cost_usd: 0,
              usage: { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } };
          }
        },
        interrupt: () => Promise.resolve(),
        close() { /* synthetic */ },
      };
    },
  });
  const issuer = createTokenIssuer({ apiKey: 'fake', apiSecret: 'fake', url: 'ws://localhost' },
    { sign: () => 'synthetic' });
  const bridge = new PhoneBridge(nullLogger);
  const server = createServer(createHandler(backend, new SessionTracker(), nullLogger, issuer, { bridge, places: {} }, hub));
  const client = new Client({ name: 'test', version: '1' });
  try {
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    if (!address || typeof address === 'string') throw new Error('missing loopback address');
    const base = 'http://127.0.0.1:' + String(address.port);
    const post = (path: string, body: unknown, headers: Record<string, string> = {}) =>
      fetch(base + '/v1/' + path, { method: 'POST', headers, body: JSON.stringify(body) });
    const one = { id: randomUUID(), confidence: 1, active: false, headset: false };
    const two = { ...one, id: randomUUID(), active: true, confidence: 0.95 };
    const ha = { ...one, id: randomUUID(), satellite: 'assist_satellite.den' };
    const desk = hub.devices.authenticate(auth('5').authorization);
    if (!desk) throw new Error('missing desktop');
    expect(() => hub.devices.bind('voice-android-' + randomUUID(), desk)).toThrow('invalid phone session');
    const session = 'voice-android-' + randomUUID();
    hub.devices.bind(session, desk, true);
    expect(hub.devices.call(session)).toMatchObject({ wake: true, limited: true });
    hub.devices.release(session);
    expect((await post('voice/token', {}, { ...auth('5'), 'x-mentat-wake': randomUUID() })).status).toBe(403);
    expect((await post('voice/token', {})).status).toBe(403);
    expect((await post('voice/token', {}, auth('3'))).status).toBe(403);
    expect((await post('wake/claim', ha, auth('1'))).status).toBe(403);
    const results = await Promise.all([one, two, ha].map(async (claim, index) =>
      (await post(index === 2 ? 'wake/claim' : 'wake/verify', index === 2 ? claim : { ...claim, pcm16le }, auth(String(index + 1)))).json()));
    expect(results).toEqual([{ id: one.id, won: false }, { id: two.id, won: true }, { id: ha.id, won: false }]);
    const grant = (digit: string) => post('voice/token', { owner: 'josh' }, { ...auth(digit), 'x-mentat-wake': two.id });
    expect((await grant('1')).status).toBe(403);
    const response = await grant('2');
    expect(response.status).toBe(200);
    expect((await grant('2')).status).toBe(403);
    const { room } = await response.json() as { room: string };
    const session_id = 'voice-' + room;
    const bound = hub.devices.call(session_id);
    if (!bound) throw new Error('unbound call');
    const trusted = { 'x-mentat-worker': worker };
    expect((await post('voice/identity', { session_id }, auth('2'))).status).toBe(403);
    expect(await (await post('voice/identity', { session_id }, trusted)).json()).toEqual({ owner: 'justin', wake: true });
    const turn = { session_id, text: 'Set a timer', meta: { turn_id: 'a'.repeat(32), surface: 'voice', user: 'josh' } };
    expect((await post('conversation', turn, auth('2'))).status).toBe(403);
    expect((await post('conversation', turn, trusted)).status).toBe(200);
    expect(optionsSeen).toHaveLength(1);
    expect(optionsSeen[0]?.systemPrompt).toContain('Justin');
    expect(optionsSeen[0]?.systemPrompt).not.toContain('canary');
    expect(optionsSeen[0]?.persistSession).toBe(false);
    expect(Object.keys(optionsSeen[0]?.mcpServers ?? {})).toEqual(['mentat', 'house']);
    const headers = { 'x-mentat-route': bound.route };
    expect(optionsSeen[0]?.mcpServers?.mentat).toMatchObject({ headers });
    const stream = async (digit: string) => fetch(base + '/v1/phone/commands',
      { headers: { ...auth(digit), 'x-mentat-phone': 'android' }, signal: AbortSignal.timeout(4000) });
    const justin = await stream('2');
    const josh = await stream('1');
    await client.connect(new StreamableHTTPClientTransport(new URL(base + '/mcp'), { requestInit: { headers } }) as Transport);
    const timer = client.callTool({ name: 'set_timer', arguments: { seconds: 42 } });
    const chunk = await justin.body?.getReader().read();
    const command = JSON.parse(new TextDecoder().decode(chunk?.value as Uint8Array)) as { id: string };
    expect(command).toMatchObject({ kind: 'timer', seconds: 42 });
    for (const digit of ['1', '2']) {
      expect((await post('phone/results', { id: command.id, status: 'ok', detail: digit }, auth(digit))).status).toBe(204);
    }
    await expect(timer).resolves.toMatchObject({ content: [{ text: '2' }] });
    await josh.body?.cancel();
    await backend.closeSession(session_id, { writeUp: true });
    expect(hub.devices.callForRoute(bound.route)).toBeUndefined();
    expect((await post('conversation', turn, trusted)).status).toBe(403);
    expect((await post('voice/token', {}, auth('1'))).status).toBe(200);
    expect(optionsSeen[1]?.systemPrompt).toContain('Private prompt canary');
    expect((await post('voice/token', {}, auth('2'))).status).toBe(200);
    expect(optionsSeen[2]?.systemPrompt).toContain('Justin');
    expect(optionsSeen[2]?.systemPrompt).not.toContain('canary');
    const other = hub.devices.authenticate(auth('1').authorization);
    if (!other) throw new Error('missing phone');
    const wakeSession = 'voice-android-' + randomUUID();
    hub.devices.bind(wakeSession, other, true);
    await backend.prestartVoiceSession(wakeSession);
    expect(optionsSeen[3]?.systemPrompt).toContain('Josh');
    expect(optionsSeen[3]?.systemPrompt).not.toContain('canary');
    expect(optionsSeen[3]?.persistSession).toBe(false);
  } finally {
    await client.close();
    await backend.close();
    hub.close();
    bridge.close();
    server.closeAllConnections();
    server.close();
  }
});

it('keeps trusted endpoints off the phone listener even for valid phones', async () => {
  const hub = new PhoneHub(devices, worker, nullLogger);
  const server = createServer(phoneIngress(hub, (_, res) => { res.writeHead(204).end(); }));
  try {
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    if (!address || typeof address === 'string') throw new Error('missing loopback address');
    const request = async (path: string, digit = '2', method = 'POST') =>
      (await fetch('http://127.0.0.1:' + String(address.port) + path, { method, headers: auth(digit) })).status;
    for (const path of ['/mcp', '/v1/conversation', '/v1/voice/identity', '/v1/prepare', '/v1/voice/token?test', '/v1/wake/claim', '/v1/wake/clip']) {
      expect(await request(path)).toBe(404);
    }
    expect(await request('/v1/phone/commands', '1', 'GET')).toBe(204);
    expect(await request('/v1/phone/commands', '5', 'GET')).toBe(403);
    expect(await request('/v1/phone/results', '5')).toBe(403);
    expect(await request('/v1/voice/token', '5')).toBe(403);
    expect(await request('/v1/wake/verify', '5')).toBe(204);
    for (const path of ['/v1/phone/results', '/v1/voice/token', '/v1/wake/verify']) {
      expect(await request(path)).toBe(204);
      for (const digit of ['3', '4', '0']) expect(await request(path, digit)).toBe(403);
    }
  } finally {
    hub.close();
    server.closeAllConnections();
    server.close();
  }
});

it('binds one short diagnostic clip per fresh winner and loser without consuming a voice grant', async () => {
  const { hub, received } = await fixture();
  const backend = new ClaudeCode({ bin: '/unused', logger: nullLogger, policy: turnPolicy(nullLogger) });
  const handler = createHandler(backend, new SessionTracker(), nullLogger, undefined, undefined, hub);
  const local = createServer(handler);
  const phone = createServer(phoneIngress(hub, handler));
  const recorded = vi.spyOn(voiceHistory, 'history').mockImplementation(() => undefined);
  vi.stubEnv('MENTAT_HISTORY_SOCKET', '/test-only');
  try {
    const listen = async (server: typeof local) => {
      await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
      const address = server.address();
      if (!address || typeof address === 'string') throw new Error('missing loopback address');
      return 'http://127.0.0.1:' + String(address.port) + '/v1/wake/';
    };
    const ha = await listen(local);
    const mobile = await listen(phone);
    const claim = async (digit: string, id: string, quality: number) => {
      const response = await fetch((digit === '3' ? ha + 'claim' : mobile + 'verify'), {
        method: 'POST', headers: auth(digit),
        body: JSON.stringify({ id, quality, confidence: 1, active: false, headset: false,
          ...(digit === '3' ? { satellite: 'assist_satellite.den' } : { pcm16le }) }),
      });
      return { decision: await response.json(), clip: response.headers.get('x-mentat-wake-clip') };
    };
    const upload = async (digit: string, id: string, size = 2, type = 'application/octet-stream') =>
      (await fetch((digit === '3' ? ha : mobile) + 'clip', {
        method: 'POST', headers: { ...auth(digit), 'content-type': type, 'x-mentat-wake': id },
        body: Buffer.alloc(size, 17),
      })).status;
    const mine = randomUUID(), other = randomUUID(), speaker = randomUUID();
    expect(await Promise.all([claim('1', mine, 96), claim('2', other, 84), claim('3', speaker, 80)])).toEqual([
      { decision: { id: mine, won: true }, clip: null },
      { decision: { id: other, won: false }, clip: null },
      { decision: { id: speaker, won: false }, clip: speaker },
    ]);
    expect(await upload('2', mine)).toBe(404);
    expect(await upload('2', other)).toBe(404);
    expect(await upload('1', speaker)).toBe(404);
    expect(await upload('1', mine, 96000)).toBe(404);
    expect(await upload('3', speaker, 16000)).toBe(204);
    expect(hub.arbiter.consume('one', mine)).toBe(true);
    expect(await upload('1', mine)).toBe(404);
    expect((await claim('1', mine, 96)).clip).toBeNull();
    expect(await upload('1', mine)).toBe(404);
    for (const [size, type] of [[3, undefined], [96002, undefined], [4, 'text/plain']] as const) {
      const id = randomUUID();
      expect((await claim('3', id, 65)).clip).toBe(id);
      expect(await upload('3', id, size, type)).toBe(400);
    }
    const clips = recorded.mock.calls.map(([entry]) => entry).filter(entry => entry.event === 'wake.clip');
    expect(clips).toHaveLength(2);
    expect(received.map(b => b.toString('base64'))).toEqual([pcm16le, pcm16le]);
    expect(clips[0]).toMatchObject({ claim: mine, session: 'wake-' + mine, device: 'one', outcome: 'won',
      metrics: { samples: 48000, duration_ms: 3000 } });
    expect(clips[1]).toMatchObject({ claim: speaker, device: 'assist_satellite.den', outcome: 'lost' });
    expect(clips[0]?.pcm16le?.every(byte => byte === 0)).toBe(true);
    vi.stubEnv('MENTAT_HISTORY_SOCKET', '');
    expect((await claim('1', randomUUID(), 80)).clip).toBeNull();
  } finally {
    vi.unstubAllEnvs();
    recorded.mockRestore();
    for (const server of [local, phone]) { server.closeAllConnections(); server.close(); }
    hub.close();
    await backend.close();
  }
});

it('rejects a louder phone before election without losing the satellite or storing the tail', async () => {
  const { hub, received } = await fixture('0');
  const device = hub.devices.authenticate(auth('1').authorization);
  if (!device) throw new Error('no device');
  const recorded = vi.spyOn(voiceHistory, 'history').mockImplementation(() => undefined);
  vi.stubEnv('MENTAT_HISTORY_SOCKET', '/test-only');
  const { signal } = new AbortController();
  const meta = { confidence: 1, active: false, headset: false };
  const input = { ...meta, id: randomUUID(), quality: 99, pcm16le };
  const speaker = { ...meta, id: randomUUID(), quality: 20, satellite: 'assist_satellite.den' };
  try {
    const decision = hub.verification.claim(hub.arbiter, device, input, signal);
    const replay = hub.verification.claim(hub.arbiter, device, input, signal);
    const satellite = hub.arbiter.claim('ha', 'satellite', speaker);
    expect(await Promise.all([decision, replay, satellite])).toEqual([
      { id: input.id, won: false }, { id: input.id, won: false }, { id: speaker.id, won: true },
    ]);
    expect(received).toHaveLength(1);
    expect(hub.arbiter.consume(device.id, input.id)).toBe(false);
    expect(recorded.mock.calls.map(([r]) => [r.event, r.outcome])).toEqual([
      ['wake.verification', 'rejected'], ['wake.result', 'lost'], ['wake.clip', 'lost'],
    ]);
    expect(recorded.mock.calls[2]?.[0].pcm16le).toHaveLength(96000);
  } finally {
    vi.unstubAllEnvs();
    recorded.mockRestore();
  }
});

it('refuses missing, oversized, odd or invalid verification audio before opening the socket', async () => {
  const { hub, received } = await fixture();
  const device = hub.devices.authenticate(auth('1').authorization);
  if (!device) throw new Error('no device');
  const meta = { confidence: 1, active: false, headset: false, id: randomUUID() };
  for (const pcm of [undefined, 'wrong', pcm16le + '\n',
    ...[3200, 3203, 99202].map(n => Buffer.alloc(n).toString('base64'))]) {
    await expect(hub.verification.claim(hub.arbiter, device, { ...meta, pcm16le: pcm },
      new AbortController().signal)).rejects.toThrow();
  }
  expect(received).toHaveLength(0);
});

it.each(['', '10', '1\n'])('requires a single explicit positive byte, refusing %j', async answer => {
  const { hub } = await fixture(answer);
  const device = hub.devices.authenticate(auth('1').authorization);
  if (!device) throw new Error('no device');
  const input = { confidence: 1, active: false, headset: false, id: randomUUID(), pcm16le };
  const decision = await hub.verification.claim(hub.arbiter, device, input, new AbortController().signal);
  expect(decision.won).toBe(false);
  expect(hub.arbiter.consume(device.id, input.id)).toBe(false);
});

it('fails closed on missing, cancelled or stalled verification', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'verify-stall-'));
  const path = join(dir, 'socket');
  const server = socketServer(socket => {
    socket.on('error', () => socket.destroy());
    socket.resume();
  });
  try {
    const { signal } = new AbortController();
    const pcm = Buffer.alloc(99200);
    expect(await checkWake('', pcm, signal)).toBe('unavailable');
    expect(await checkWake(path, pcm, signal)).toBe('unavailable');
    await new Promise<void>(resolve => server.listen(path, resolve));
    const controller = new AbortController();
    const pending = checkWake(path, pcm, controller.signal);
    controller.abort();
    expect(await pending).toBe('unavailable');
    expect(await checkWake(path, pcm, signal)).toBe('unavailable');
  } finally {
    server.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
