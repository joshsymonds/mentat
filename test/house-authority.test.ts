import { mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Duplex } from 'node:stream';

import type { Options } from '@anthropic-ai/claude-agent-sdk';
import { beforeEach, expect, it, onTestFinished, vi } from 'vitest';

import type { Event } from '../src/backend.ts';
import { ClaudeCode, type ClaudeCodeConfig } from '../src/claudecode.ts';
import { serveHouseChannel } from '../src/house-channel.ts';
import type { HouseAdmission } from '../src/house-session.ts';
import { startJanitor } from '../src/janitor.ts';
import { nullLogger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';
import { dispatchHousehold, SessionTracker } from '../src/server.ts';

const interactionId = '11111111-1111-4111-8111-111111111111';
const admission: HouseAdmission = {
  interactionId, version: 'house-v1', room: `house-v1-${interactionId}`,
  sessionId: `voice-house-v1-${interactionId}`, participant: `adapter-${interactionId}`,
  satellite: 'sat', device: 'device', area: 'Kitchen',
  surface: 'home-assistant', approval: 'household',
};
const request = { admission, text: 'trial-canary' };
const ordinary = { sessionId: 'ordinary', meta: { surface: 'home-assistant' }, text: 'ordinary question' };
const fixture = readFileSync(new URL('./fixtures/turn-with-tool.jsonl', import.meta.url), 'utf8');
const result = JSON.parse(fixture.trim().split('\n').at(-1) ?? '') as Record<string, unknown>;
const ha = 'mcp__house__home_devices';
const signal = new AbortController().signal;

beforeEach(() => {
  vi.useFakeTimers({ now: 0, toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  return () => { vi.useRealTimers(); };
});

function barrier() {
  let open!: () => void;
  const wait = new Promise<void>(resolve => { open = resolve; });
  return { wait, open };
}

function setup(config: Partial<ClaudeCodeConfig> = {}, respond = (_n: number): Promise<unknown[]> =>
  Promise.resolve([result])) {
  const children: Options[] = [];
  const inputs: string[] = [];
  const interrupt = vi.fn(() => Promise.resolve());
  const backend = new ClaudeCode({
    bin: '/pinned/claude', logger: nullLogger, policy: turnPolicy(config.logger ?? nullLogger),
    now: () => 0,
    queryFn: ({ prompt, options }) => {
      children.push(options);
      return {
        async *[Symbol.asyncIterator]() {
          for await (const input of prompt) {
            const n = inputs.push(JSON.stringify(input.message.content));
            yield* await respond(n);
          }
        },
        interrupt,
        close: () => undefined,
      };
    },
    ...config,
  });
  onTestFinished(() => backend.close());
  return { backend, children, inputs, interrupt };
}

async function drain(events: AsyncIterable<Event>) {
  const seen: Event[] = [];
  for await (const event of events) seen.push(event);
  return seen;
}

async function check(options: Options | undefined, name: string, allow: boolean) {
  const hook = options?.hooks?.PreToolUse?.[0]?.hooks[1];
  if (!hook || !options.canUseTool) throw new Error('missing SDK permission callback');
  const decision = await options.canUseTool(name, {}, { signal, toolUseID: name });
  expect(decision.behavior, name).toBe(allow ? 'allow' : 'deny');
  const pre = await hook({
    hook_event_name: 'PreToolUse', session_id: 'child', transcript_path: '/fixture',
    cwd: '/fixture', tool_name: name, tool_input: {}, tool_use_id: name,
  }, name, { signal });
  if (allow) expect(pre, name).toEqual({});
  else expect(pre, name).toMatchObject({ hookSpecificOutput: { permissionDecision: 'deny' } });
}

it('both permission paths enforce active household authority', async () => {
  const delayed = barrier();
  const policy = turnPolicy(nullLogger);
  const { backend, children } = setup({ policy: async (...args) => {
    if (args[0] === 'ToolSearch') await delayed.wait;
    return policy(...args);
  } });
  const stream = await dispatchHousehold(backend, request);
  for (const tool of [ha, 'mcp__shimmer__web_search', 'mcp__mentat__memory_read']) {
    await check(children[0], tool, true);
  }
  for (const tool of ['send_sms', 'memory_lookup', 'memory_save', 'end_conversation', 'set_voice_mode', 'unknown']) {
    await check(children[0], 'mcp__mentat__' + tool, false);
  }
  await check(children[0], 'mcp__homeassistant__HassTurnOn', false);
  await check(children[0], 'mcp__homeassistant__intent__HassCancelAllTimers', false);
  const old = children[0]?.canUseTool?.('ToolSearch', {}, { signal, toolUseID: 'late' });
  await drain(stream);
  const next = await dispatchHousehold(backend, request);
  delayed.open();
  await expect(old).resolves.toMatchObject({ behavior: 'deny' });
  await check(children[0], 'ToolSearch', true);
  await drain(next);
});

it('prepared resumed idle and draining children deny tools without authority', async () => {
  const { backend, children, interrupt, inputs } = setup();
  await backend.prepare({ meta: ordinary.meta });
  await check(children[0], ha, false);
  await drain(await backend.converse(ordinary));
  await backend.closeSession(ordinary.sessionId);
  await drain(await backend.converse(ordinary));
  expect(children[1]?.resume).toBe(result.session_id);
  await check(children[1], ha, false);

  const early = new AbortController();
  const starting = dispatchHousehold(backend, request, early.signal);
  early.abort();
  await expect(starting).rejects.toThrow();
  await check(children[2], ha, false);
  const controller = new AbortController();
  const active = await dispatchHousehold(backend, request, controller.signal);
  const waiting = new AbortController();
  const queued = dispatchHousehold(backend, { admission, text: 'queued' }, waiting.signal);
  const draining = barrier();
  const release = barrier();
  interrupt.mockImplementationOnce(() => { draining.open(); return release.wait; });
  controller.abort();
  await check(children[2], ha, false);
  const finished = drain(active);
  await draining.wait;
  waiting.abort();
  await check(children[2], ha, false);
  release.open();
  await expect(finished).resolves.toEqual([]);
  await expect(queued).rejects.toThrow();
  expect(inputs).toHaveLength(3);
  expect(inputs[2]).toContain(request.text);
  await check(children[2], ha, false);
});

it('trial prompts and janitor inputs exclude personal and cancelled content', async () => {
  const { backend, children, inputs } = setup({
    systemPrompt: 'personal-canary', voiceGateway: { url: 'https://phone.invalid', callerKey: 'phone-canary' },
    memory: { index: () => Promise.resolve('index-canary'), tombstones: () => Promise.resolve('') },
    mcpServers: { homeassistant: { type: 'http', url: 'https://ha.invalid' } },
    fetch: (_url, init) => {
      if (typeof init?.body !== 'string') return Promise.resolve(new Response(null, { status: 405 }));
      const rpc = JSON.parse(init.body) as { id?: number; method: string };
      if (rpc.id === undefined) return Promise.resolve(new Response(null, { status: 202 }));
      const data = rpc.method === 'initialize'
        ? { protocolVersion: '2025-11-25', capabilities: { prompts: {} }, serverInfo: { name: 'ha', version: '1' } }
        : rpc.method === 'prompts/list' ? { prompts: [{ name: 'reference' }] }
          : { messages: [{ role: 'user', content: { type: 'text', text: 'HA reference' } }] };
      return Promise.resolve(Response.json({ jsonrpc: '2.0', id: rpc.id, result: data }));
    },
  });
  const tracker = new SessionTracker(() => 0);
  const stop = startJanitor(tracker, backend, 0, nullLogger);
  onTestFinished(stop);
  const close = vi.spyOn(backend, 'closeSession');
  await drain(await backend.converse(ordinary));
  tracker.trackSession(ordinary.sessionId);
  await drain(await dispatchHousehold(backend, request));
  const controller = new AbortController();
  const cancelled = await dispatchHousehold(backend, { admission, text: 'cancelled-canary' }, controller.signal);
  controller.abort();
  await drain(cancelled);
  tracker.trackSession(admission.sessionId);
  const prompt = children[1]?.systemPrompt;
  expect(prompt).toContain(readFileSync('voice/spoken-style.txt', 'utf8').trim());
  for (const rule of ['reply with nothing at all', '[spoken in: <area>]', 'HA reference', 'Session surface: home-assistant']) {
    expect(prompt).toContain(rule);
  }
  expect(JSON.stringify(children[1])).not.toContain('canary');
  await vi.advanceTimersByTimeAsync(30_000);
  for (const call of close.mock.results) {
    if (call.type === 'return') await call.value;
  }
  expect(close).toHaveBeenCalledWith(admission.sessionId, { writeUp: true });
  expect(inputs[2]).toContain('cancelled-canary');
  expect(inputs).toHaveLength(4);
  expect(inputs[3]).toContain(ordinary.text);
  expect(inputs[3]).toContain(result.result);
  expect(inputs[3]).not.toMatch(/trial-canary|cancelled-canary/);
});

it('warms only the admitted child without dispatching a turn or granting tools', async () => {
  const { backend, inputs, children } = setup();
  const tracker = new SessionTracker(() => 0);
  const stream = new Duplex({ read() { /* no dispatch yet */ } });
  const finished = serveHouseChannel(admission, backend, tracker, stream);
  try {
    await new Promise<void>(resolve => setImmediate(resolve));
    expect(children).toHaveLength(1);
    expect(children[0]?.persistSession).toBe(false);
    await check(children[0], ha, false);
    expect(inputs).toEqual([]);
    expect(tracker.expireIdle(0)).toEqual([]);
    await drain(await dispatchHousehold(backend, request));
    expect(children).toHaveLength(1);
    expect(inputs).toHaveLength(1);
  } finally {
    stream.push(null);
    await finished;
  }
  await drain(await dispatchHousehold(backend, request));
  expect(children).toHaveLength(2);
});

it('private channel cancels only its response and never replays uncertain work', async () => {
  const started = barrier();
  const released = barrier();
  const failed = barrier();
  const answered = barrier();
  const { backend, inputs, interrupt, children } = setup({}, async n => {
    if (n === 1) {
      started.open();
      await released.wait;
    }
    if (n === 2) throw new Error('uncertain-canary');
    return [result];
  });
  interrupt.mockImplementation(() => { released.open(); return Promise.resolve(); });
  const other = await backend.converse(ordinary);
  const tracker = new SessionTracker(() => 0);
  const close = vi.spyOn(backend, 'closeSession');
  const lines: string[] = [];
  function connect() {
    const stream = new Duplex({
      read() { /* controls are pushed by the worker */ },
      write(chunk: Buffer, _encoding, done) {
        lines.push(chunk.toString());
        if (lines.length === 1) failed.open();
        else answered.open();
        done();
      },
    });
    const finished = serveHouseChannel(admission, backend, tracker, stream);
    const send = (fields: object) => stream.push(Buffer.from(JSON.stringify({ interactionId, ...fields }) + '\n'));
    return { stream, finished, send };
  }
  const first = '22222222-2222-4222-8222-222222222222';
  const second = '33333333-3333-4333-8333-333333333333';
  const third = '44444444-4444-4444-8444-444444444444';
  const dispatch = (responseId: string) => ({ kind: 'dispatch', responseId, request });
  const { send, finished } = connect();
  send(dispatch(first));
  await started.wait;
  expect(tracker.expireIdle(0)).toEqual([]);
  send({ kind: 'cancel', responseId: second });
  send(dispatch(first));
  send({ kind: 'cancel', responseId: first });
  send(dispatch(second));
  send({ kind: 'cancel', responseId: first });
  await failed.wait;
  expect(JSON.parse(lines[0] ?? '')).toEqual({
    kind: 'event', interactionId, responseId: second, event: { kind: 'error', message: 'household turn failed' },
  });
  send(dispatch(second));
  send(dispatch(third));
  await answered.wait;
  send({ kind: 'teardown' });
  await finished;
  expect(lines).toHaveLength(2);
  expect(JSON.parse(lines[1] ?? '')).toMatchObject({ responseId: third, event: { kind: 'done' } });
  expect(inputs).toHaveLength(3);
  expect(interrupt).toHaveBeenCalledTimes(2);
  expect(tracker.expireIdle(0)).toEqual([admission.sessionId]);
  await check(children[0], ha, true);
  const beforeStart = connect();
  beforeStart.send(dispatch(first));
  beforeStart.send({ kind: 'cancel', responseId: first });
  beforeStart.send({ kind: 'teardown' });
  await beforeStart.finished;
  const foreign = connect();
  foreign.send({ ...dispatch(first), request: { ...request, admission: { ...admission, area: 'Hall' } } });
  await foreign.finished;
  const disconnected = connect();
  disconnected.stream.destroy(new Error('disconnect-canary'));
  await disconnected.finished;
  const eof = connect();
  eof.stream.push(null);
  await eof.finished;
  // One child replacement for the interrupted turn plus five channel closes.
  expect(close.mock.calls).toEqual(Array.from({ length: 6 }, () => [admission.sessionId]));
  expect(inputs).toHaveLength(3);
  expect((await drain(other)).at(-1)?.kind).toBe('done');
});

it('trial logs recordings and restart state exclude canaries', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'mentat-trial-'));
  onTestFinished(() => { rmSync(dir, { recursive: true, force: true }); });
  const log = vi.fn();
  const config = {
    statePath: join(dir, 'state'), recordDir: dir,
    logger: { info: log, warn: log, error: log },
  };
  const { backend, children, interrupt } = setup(config, n => {
    if (n === 1) return Promise.resolve([result]);
    if (n === 2) return Promise.resolve([
      { ...result, type: 'novel-canary' },
      JSON.parse(fixture.split('\n').find(line => line.startsWith('{"type":"assistant"') &&
        line.includes('"name":"ToolSearch"'))?.replace('ToolSearch', 'tool-canary') ?? '') as unknown,
      { ...result, session_id: 'uuid-canary', result: 'answer-canary' },
    ]);
    if (n === 3) return Promise.resolve([{ ...result, result: 'cancelled-canary' }]);
    return Promise.reject(new Error('failure-canary'));
  });
  await drain(await backend.converse(ordinary));
  const trial = await dispatchHousehold(backend, request);
  await check(children[1], 'unknown-canary', false);
  await drain(trial);
  expect(children[1]?.persistSession).toBe(false);
  expect(log).toHaveBeenCalledWith('claudecode: unknown SDK message', expect.objectContaining({ raw: '[redacted]' }));
  const controller = new AbortController();
  const cancelled = await dispatchHousehold(backend, request, controller.signal);
  controller.abort();
  await drain(cancelled);
  interrupt.mockRejectedValueOnce(new Error('interrupt-canary'));
  await expect(drain(await dispatchHousehold(backend, request))).rejects.toThrow('failure-canary');
  await backend.close();
  const restarted = setup(config);
  await drain(await dispatchHousehold(restarted.backend, request));
  expect(restarted.children[0]?.resume).toBeUndefined();
  expect(readdirSync(dir).sort()).toEqual(['ordinary.jsonl', 'state']);
  expect(JSON.parse(readFileSync(config.statePath, 'utf8'))).toEqual({ ordinary: result.session_id });
  expect(JSON.stringify(log.mock.calls)).not.toContain('canary');
});
