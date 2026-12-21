import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import type { Options } from '@anthropic-ai/claude-agent-sdk';
import { expect, it, onTestFinished, vi } from 'vitest';

import type { Event } from '../src/backend.ts';
import { ClaudeCode } from '../src/claudecode.ts';
import type { HouseAdmission } from '../src/house-session.ts';
import { nullLogger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';
import { createHandler, dispatchHousehold, SessionTracker } from '../src/server.ts';
import { createTokenIssuer, type TokenIssuer } from '../src/voicetoken.ts';
import { toWireLine } from '../src/wire.ts';

const id = '11111111-1111-4111-8111-111111111111';
const admission: HouseAdmission = {
  version: 'house-v1', interactionId: id, room: `house-v1-${id}`,
  sessionId: `voice-house-v1-${id}`, participant: `adapter-${id}`,
  satellite: 'sat-1', device: 'device-1', area: 'Kitchen',
  approval: 'household', surface: 'home-assistant',
};
const reserved = [admission.sessionId, 'voice-house-v1-', 'voice-house-v1-bad'];
const request = { admission, text: 'Lights on' };
const meta = { surface: 'home-assistant' };
const fixture = readFileSync(new URL('./fixtures/turn-with-tool.jsonl', import.meta.url), 'utf8');
const result = JSON.parse(fixture.trim().split('\n').at(-1) ?? '') as Record<string, unknown>;

function prompts(...texts: string[]) {
  return texts.map(text => [{ type: 'text', text }]);
}

function setup(statePath?: string, { endFirstChild = false } = {}) {
  const children: { options: Options; inputs: unknown[] }[] = [];
  const interrupt = vi.fn(() => Promise.resolve());
  const policy = vi.fn(turnPolicy(nullLogger));
  const backend = new ClaudeCode({
    bin: '/pinned/claude', logger: nullLogger, policy, now: () => 0,
    model: 'default-model', voiceModel: 'phone-model',
    voiceGateway: { url: 'https://phone.invalid', callerKey: 'phone-key' },
    ...(statePath !== undefined && { statePath }),
    queryFn: ({ prompt, options }) => {
      const inputs: unknown[] = [];
      const index = children.push({ options, inputs });
      return {
        async *[Symbol.asyncIterator]() {
          for await (const input of prompt) {
            // Clock formatting and freshness have their own tests.
            inputs.push(JSON.parse(JSON.stringify(input.message.content).replace(/\[Local time is [^\]]+\]\\n/g, '')) as unknown);
            if (endFirstChild && index === 1) return;
            yield { ...result, session_id: `child-${String(index)}` };
          }
        },
        interrupt,
        close: () => undefined,
      };
    },
  });
  onTestFinished(() => backend.close());
  return { backend, children, policy, interrupt };
}

const issuer = createTokenIssuer(
  { apiKey: 'key', apiSecret: 'secret', url: 'wss://phone.invalid' },
  { uuid: () => id, now: () => new Date(0) },
);

async function listen(backend: ClaudeCode, tokens: TokenIssuer = issuer) {
  const server = createServer(createHandler(backend, new SessionTracker(() => 0), nullLogger, tokens));
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  onTestFinished(() => server[Symbol.asyncDispose]());
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('missing listener');
  return (path: string, body: unknown) => fetch(`http://127.0.0.1:${String(address.port)}/v1/${path}`, {
    method: 'POST', body: JSON.stringify(body),
  });
}

async function finish(stream: Promise<AsyncIterable<Event>>) {
  const events: Event[] = [];
  for await (const event of await stream) events.push(event);
  expect(events.at(-1)?.kind).toBe('done');
  return events;
}

it('public conversation cannot select reserved sessions', async () => {
  const { backend, children } = setup();
  const converse = vi.spyOn(backend, 'converse');
  const post = await listen(backend);
  for (const session_id of reserved) {
    for (const surface of ['chat', 'voice', 'home-assistant']) {
      expect((await post('conversation', {
        ...request, session_id, meta: { ...admission, surface, user: 'josh' },
      })).status).toBe(400);
    }
  }
  expect(converse).not.toHaveBeenCalled();
  expect(children).toHaveLength(0);
});

it('prepare cannot reserve or donate a household session', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  onTestFinished(() => { vi.useRealTimers(); });
  const { backend, children } = setup();
  const prepare = vi.spyOn(backend, 'prepare');
  const post = await listen(backend);
  for (const key of ['session_id', 'sessionId']) {
    for (const session of reserved) {
      for (const body of [{ meta, [key]: session }, { meta: { ...meta, [key]: session } }]) {
        expect((await post('prepare', body)).status).toBe(400);
        expect(prepare).not.toHaveBeenCalled();
        await expect(backend.prepare(body)).rejects.toThrow(/reserved/);
        prepare.mockClear();
      }
    }
  }
  expect(children).toHaveLength(0);
  expect((await post('prepare', { meta })).status).toBe(202);
  await finish(dispatchHousehold(backend, request));
  await finish(backend.converse({ sessionId: 'ha-local', meta, text: 'ordinary' }));
  expect(children.map(child => child.inputs)).toEqual([prompts('ordinary'), prompts('[spoken in: Kitchen]\nLights on')]);
});

it('ordinary resume and prestart cannot reach reserved sessions', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'house-'));
  onTestFinished(() => { rmSync(dir, { recursive: true }); });
  const path = join(dir, 'state.json');
  writeFileSync(path, JSON.stringify({ [admission.sessionId]: 42 }));
  expect(() => setup(path)).toThrow(/non-string uuid/);
  writeFileSync(path, JSON.stringify({
    'ha-alias': 'old-house',
    ...Object.fromEntries(reserved.map(key => [key, 'old-house'])), 'ha-old': 'ordinary',
  }));
  const { backend, children } = setup(path);
  for (const sessionId of reserved) {
    await expect(backend.converse({ sessionId, meta, text: 'spoof' })).rejects.toThrow(/reserved/);
    await expect(backend.prestartVoiceSession(sessionId)).rejects.toThrow(/reserved/);
  }
  expect(children).toHaveLength(0);
  await finish(dispatchHousehold(backend, request));
  await expect(backend.converse({ sessionId: admission.sessionId, text: 'spoof' })).rejects.toThrow(/reserved/);
  await expect(backend.prestartVoiceSession(admission.sessionId)).rejects.toThrow(/reserved/);
  await backend.closeSession(admission.sessionId);
  await finish(dispatchHousehold(backend, request));
  await finish(backend.converse({ sessionId: 'ha-old', text: 'resume', meta }));
  await finish(backend.converse({ sessionId: 'ha-alias', text: 'fresh', meta }));
  expect(children.map(child => child.options.resume)).toEqual([undefined, undefined, 'ordinary', undefined]);
  expect(JSON.parse(readFileSync(path, 'utf8'))).toEqual({ 'ha-old': 'child-3', 'ha-alias': 'child-4' });
  const restarted = setup(path);
  await finish(restarted.backend.converse({ sessionId: 'ha-old', text: 'again', meta }));
  expect(restarted.children[0]?.options.resume).toBe('child-3');
});

it('never replays an uncertain household dispatch', async () => {
  const { backend, children } = setup(undefined, { endFirstChild: true });
  const stream = await dispatchHousehold(backend, request);
  const events: Event[] = [];
  await expect((async () => {
    for await (const event of stream) events.push(event);
  })()).rejects.toThrow('claudecode: session ended mid-turn');
  expect(events.map(event => event.kind)).not.toContain('done');
  const original = prompts('[spoken in: Kitchen]\nLights on');
  expect(children.map(child => child.inputs)).toEqual([original]);

  await finish(dispatchHousehold(backend, { admission, text: 'Lights off' }));
  expect(children.map(child => child.inputs)).toEqual([original, prompts('[spoken in: Kitchen]\nLights off')]);
});

it('ordinary HA never replays a potentially executed action after an empty child stream', async () => {
  const { backend, children } = setup(undefined, { endFirstChild: true });
  await expect(finish(backend.converse({ sessionId: 'ha-local', meta, text: 'ordinary' }))).rejects.toThrow('session ended mid-turn');
  expect(children.map(child => child.inputs)).toEqual([prompts('ordinary')]);
});

it('internal household dispatch binds trusted context per turn', async () => {
  const { backend, children, policy, interrupt } = setup();
  const malformed = 'bad';
  for (const override of [
    { interactionId: malformed, room: `house-v1-${malformed}`, participant: `adapter-${malformed}`,
      sessionId: `voice-house-v1-${malformed}` },
    { room: 'android' }, { participant: 'pixel' }, { sessionId: 'ha-other' },
    { approval: 'phone' }, { surface: 'voice' }, { user: 'josh' },
    { device: '' }, { satellite: ' sat' }, { area: 'Kitchen\nStudy' },
  ]) {
    const invalid = { ...admission, ...override } as HouseAdmission;
    await expect(dispatchHousehold(backend, { ...request, admission: invalid })).rejects.toThrow();
  }
  const override = { ...request, model: 'phone-model' };
  await expect(dispatchHousehold(backend, override)).rejects.toThrow();
  await expect(dispatchHousehold(backend, request, AbortSignal.abort())).rejects.toThrow();
  expect(children).toHaveLength(0);
  for (const text of ['first', 'second']) {
    const copy = { ...admission };
    const stream = dispatchHousehold(backend, { admission: copy, text });
    copy.area = 'Study';
    const events = await stream;
    const options = children[0]?.options;
    expect(options).toMatchObject({
      model: 'default-model', pathToClaudeCodeExecutable: '/pinned/claude',
      settingSources: [], skills: [], strictMcpConfig: true,
    });
    expect(options?.env?.ANTHROPIC_CUSTOM_HEADERS).toBeUndefined();
    const signal = new AbortController().signal;
    expect(await options?.canUseTool?.('Read', {}, { signal, toolUseID: text })).toMatchObject({ behavior: 'deny' });
    expect(policy.mock.calls.at(-1)?.[2]).toStrictEqual({
      sessionId: admission.sessionId,
      meta: { ...meta, satellite: 'sat-1', device: 'device-1', area: 'Kitchen' },
    });
    const hook = options?.hooks?.PreToolUse?.[0]?.hooks[1];
    expect(await hook?.({
      hook_event_name: 'PreToolUse', session_id: 'child-1', transcript_path: '/fixture',
      cwd: '/fixture', tool_name: 'Read', tool_input: {}, tool_use_id: text,
    }, text, { signal })).toMatchObject({ hookSpecificOutput: { permissionDecision: 'deny' } });
    await finish(Promise.resolve(events));
  }
  expect(await children[0]?.options.canUseTool?.('Read', {}, {
    signal: new AbortController().signal, toolUseID: 'idle',
  })).toMatchObject({ behavior: 'deny' });
  expect(policy.mock.calls[0]?.[2].meta).not.toBe(policy.mock.calls[1]?.[2].meta);
  await expect(dispatchHousehold(backend, {
    ...request, admission: { ...admission, device: 'different' },
  })).rejects.toThrow(/mismatched/);
  expect(children).toHaveLength(1);
  expect(children[0]?.inputs).toEqual(prompts('[spoken in: Kitchen]\nfirst', '[spoken in: Kitchen]\nsecond'));

  vi.useFakeTimers();
  onTestFinished(() => { vi.useRealTimers(); });
  const controller = new AbortController();
  const pending = await dispatchHousehold(backend, request, controller.signal);
  controller.abort();
  expect((await pending[Symbol.asyncIterator]().next()).done).toBe(true);
  expect(interrupt).toHaveBeenCalledOnce();
});

it('phone token requests never select the house namespace', async () => {
  const { backend } = setup();
  const prestart = vi.spyOn(backend, 'prestartVoiceSession');
  const post = await listen(backend);
  const response = await post('voice/token', { ...admission, session_id: admission.sessionId, context: admission });
  expect(await response.json()).toEqual(issuer.issue());
  expect(prestart).toHaveBeenCalledWith(`voice-android-${id}`, false);
  const invalid = await listen(backend, { issue: () => ({ ...issuer.issue(), room: admission.room }) });
  expect((await invalid('voice/token', {})).status).toBe(500);
  expect(prestart).toHaveBeenCalledTimes(1);
});

it('phone and ordinary HA retain their existing routes', async () => {
  const { backend, children } = setup();
  const post = await listen(backend);
  await finish(dispatchHousehold(backend, request));
  expect((await post('voice/token', {})).status).toBe(200);
  for (const [session_id, surface] of [[`voice-android-${id}`, 'voice'], [`ha-${id}`, 'home-assistant']]) {
    const response = await post('conversation', { session_id, text: surface, meta: { surface } });
    expect(await response.text()).toContain('"kind":"done"');
  }
  expect(children.map(child => [child.options.model, child.inputs])).toEqual([
    ['default-model', prompts('[spoken in: Kitchen]\nLights on')],
    ['phone-model', prompts('voice')], ['default-model', prompts('home-assistant')],
  ]);
});

it('household dispatch leaves the public trust and wire contracts intact', async () => {
  const { backend, children } = setup();
  const post = await listen(backend);
  expect((await post('household', request)).status).toBe(404);
  const [done] = await finish(dispatchHousehold(backend, request));
  if (done?.kind !== 'done') throw new Error('missing result');
  expect((await post('conversation', { session_id: admission.sessionId, ...request })).status).toBe(400);
  const response = await post('conversation', { session_id: 'chat', ...request });
  expect(response.status).toBe(200);
  expect(response.headers.get('content-type')).toContain('application/x-ndjson');
  expect(await response.text()).toBe(String(toWireLine({
    ...done, result: { ...done.result, sessionId: 'child-2' },
  })) + '\n');
  expect(children[1]?.inputs).toEqual(prompts('Lights on'));
});
