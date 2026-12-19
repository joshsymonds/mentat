// Test-only host. Each inherited socket is bound independently of its wire input.
import { readFileSync } from 'node:fs';
import type { IncomingMessage, ServerResponse } from 'node:http';
import { Socket } from 'node:net';
import { createInterface } from 'node:readline';
import { PassThrough, Readable } from 'node:stream';
import { once } from 'node:events';

import { ClaudeCode } from '../src/claudecode.ts';
import { serveHouseChannel } from '../src/house-channel.ts';
import type { HouseAdmission } from '../src/house-session.ts';
import { turnPolicy } from '../src/policy.ts';
import { createHandler, SessionTracker } from '../src/server.ts';

interface Setup {
  rooms: { fd: number; admission: HouseAdmission }[];
  phone?: { text: string };
  statePath: string;
}

const commands = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const setup = JSON.parse((await commands.next()).value ?? '') as Setup;
const fixture = readFileSync(new URL('./fixtures/turn-with-tool.jsonl', import.meta.url), 'utf8')
  .trim().split('\n');
const result = JSON.parse(fixture.at(-1) ?? '') as Record<string, unknown>;
const delta = fixture.find(line => line.includes('"type":"text_delta"'));
if (!delta) throw new Error('missing recorded delta');
function speech(text: string) {
  const message = JSON.parse(delta ?? '') as { event: { delta: { text: string } } };
  message.event.delta.text = text;
  return message;
}

const logs: string[] = [];
function record(...args: unknown[]) { logs.push(JSON.stringify(args)); }
const logger = { info: record, warn: record, error: record };
const tracker = new SessionTracker(() => 0);
const markers = ['orchidX', 'cobaltX', 'phoneX', 'amberX'];
const actions: number[] = [];
const interrupts: number[] = [];
const closed: number[] = [];
const children: number[] = [];
const prompts: string[] = [];
let clean = true;
let release!: () => void;
const released = new Promise<void>(resolve => { release = resolve; });
class ObservedBackend extends ClaudeCode {
  override async closeSession(id: string) {
    await super.closeSession(id);
    const room = setup.rooms.find(r => r.admission.sessionId === id);
    closed.push(room ? Number(room.admission.area.slice(4)) : id === 'voice-android-test' ? 2 : -1);
  }
}
const policy = turnPolicy(logger);
const backend = new ObservedBackend({
  bin: '/test/unused', now: () => 0, logger,
  policy: (tool, input, context, call) => {
    const room = setup.rooms.find(r => r.admission.sessionId === context.sessionId);
    const meta = context.meta;
    clean &&= room ? meta.surface === 'home-assistant' && !meta.user && !meta.voice_mode &&
      meta.satellite === room.admission.satellite && meta.device === room.admission.device &&
      meta.area === room.admission.area : meta.surface === 'voice' && meta.user === 'josh';
    return policy(tool, input, context, call);
  },
  systemPrompt: 'private-card-X', statePath: setup.statePath,
  queryFn: ({ prompt, options }) => {
    let owner = -1;
    let stop!: () => void;
    const stopped = new Promise<void>(resolve => { stop = resolve; });
    return {
      async *[Symbol.asyncIterator]() {
        for await (const input of prompt) {
          const blocks = input.message.content;
          const content = typeof blocks === 'string' ? blocks : blocks.map(block =>
            block.type === 'text' ? block.text : '').join('');
          const system = JSON.stringify(options.systemPrompt);
          const index = markers.findIndex(m => content.includes(m));
          if (owner === -1) children.push(owner = index);
          clean &&= owner === index && index >= 0 &&
            !markers.some((m, i) => i !== index && (content + system).includes(m));
          const phone = index === 2;
          if (phone) {
            clean &&= content === setup.phone?.text && system.includes('private-card-X');
          } else {
            const room = setup.rooms.find(r => r.admission.area === 'Area' + String(index));
            clean &&= !!room && content.startsWith('[spoken in: ' + room.admission.area + ']') &&
              content.includes('This is a shared room') && system.includes('home-assistant') &&
              !/private-card-X|send_sms|set_voice_mode|interpreter|end_conversation/i.test(content + system) &&
              !options.resume;
          }
          prompts.push(content);
          const tool = phone ? 'mcp__mentat__send_sms' : 'mcp__homeassistant__HassTurnOn';
          const signal = new AbortController().signal;
          const permission = await options.canUseTool?.(tool, {}, { signal, toolUseID: 'probe' });
          clean &&= permission?.behavior === 'allow';
          if (!phone) {
            const denied = await options.canUseTool?.('mcp__mentat__send_sms', {}, { signal, toolUseID: 'deny' });
            clean &&= denied?.behavior === 'deny';
          }
          if (!content.includes('"request": "Actually, correction') && !content.includes('"request": "followup')) {
            const id = 'call-' + String(index);
            actions.push(index);
            yield { type: 'assistant', message: { content: [{ type: 'tool_use', name: tool, id, input: {} }] } };
            yield { type: 'user', message: { content: [
              { type: 'tool_result', tool_use_id: id, content: 'result-' + (markers[index] ?? 'invalid') },
            ] } };
          }
          yield speech('First.');
          yield speech(' Second.');
          if (phone || content.includes('"request": "hold')) {
            if (phone) console.log('phone-ready');
            await Promise.race([released, stopped]);
          }
          yield { ...result, result: 'First. Second.', session_id: 'child-' + String(index) };
        }
      },
      interrupt: () => { interrupts.push(owner); stop(); return Promise.resolve(); },
      close: () => { stop(); },
    };
  },
});

async function phoneTurn(body: object) {
  const req = Object.assign(Readable.from([Buffer.from(JSON.stringify(body))]), {
    method: 'POST', url: '/v1/conversation', headers: {},
  });
  let status = 0;
  const res = Object.assign(new PassThrough(), {
    writeHead(code: number) { status = code; },
    flushHeaders() { clean &&= status === 200; },
  });
  let output = '';
  res.on('data', (chunk: Buffer) => { output += chunk.toString(); });
  createHandler(backend, tracker, logger)(req as unknown as IncomingMessage, res as unknown as ServerResponse);
  await once(res, 'end');
  clean &&= output.includes('result-phoneX') && output.includes('"kind":"done"') &&
    !markers.some((m, i) => i !== 2 && output.includes(m));
}

const runs = setup.rooms.map(async ({ fd, admission }) => {
  await serveHouseChannel(admission, backend, tracker, new Socket({ fd, readable: true, writable: true }));
  if (setup.phone && admission.area === 'Area0') console.log('first-closed');
});
if (setup.phone) runs.push(phoneTurn(setup.phone));
await commands.next();
release();
await Promise.all(runs);
await backend.close();
clean &&= !markers.some(m => logs.join('').includes(m));
console.log(JSON.stringify({ clean, children, actions, interrupts, closed, turns: prompts.length,
  afterLocal: prompts.filter(p => p.includes('A local request intervened.') &&
    p.endsWith('{"previous": null, "request": "Actually, correction, cancel it orchidX"}') &&
    !/set a timer|hold orchidX|result-orchidX|First\.|Second\./.test(p)).length,
  bounded: prompts.filter(p => p.includes('"request": "Actually, correction') &&
    p.includes('initial orchidX') && p.includes('First.') && !p.includes('Second.')).length,
  corrections: prompts.filter(p => p.includes('"request": "Actually, correction') &&
    p.includes('"audible_prefix_estimate": "First."') && p.includes('result-orchidX') &&
    p.includes('"status": "completed"') && p.includes('"stream": "uncertain"')).length }));
