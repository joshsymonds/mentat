// Exercise the Python worker's actual envelope through HTTP and the SDK seam.
// The fake SDK sees only synthetic records and cannot make any tool calls.
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { expect, it } from 'vitest';

import { ClaudeCode } from '../src/claudecode.ts';
import { topicDispatch } from '../src/continuity.ts';
import { nullLogger } from '../src/log.ts';
import { MemoryStore } from '../src/memory.ts';
import { turnPolicy } from '../src/policy.ts';
import { createHandler, SessionTracker } from '../src/server.ts';
import { createTokenIssuer } from '../src/voicetoken.ts';

function voiceRequest(room: string, question: string): string {
  return execFileSync(process.env.HOUSE_CHECK_PYTHON ?? 'python3', ['-B', '-c', `
import json, sys
from voice.request import consult_envelope, turn_request
text = consult_envelope('Synthetic card', '', [('user', 'Old question about Blue Harbor')], sys.argv[2])
print(json.dumps(turn_request(sys.argv[1], text)))
`, room, question], { encoding: 'utf8' });
}

it('recalls a current everyday detail on personal voice, then honors forgetting on the next turn', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'mentat-context-'));
  const memory = new MemoryStore({ dir, logger: nullLogger, onForget: () => { backend.clearTopicBookmark(); } });
  const inputs: string[] = [];
  const forks: unknown[] = [];
  const backend: ClaudeCode = new ClaudeCode({
    topicHandoff: true,
    bin: '/unused', policy: turnPolicy(nullLogger), logger: nullLogger, memory,
    systemPrompt: 'Synthetic voice prompt',
    voiceGateway: { url: 'http://127.0.0.1:4100', callerKey: 'test-only' },
    queryFn: ({ prompt, options }) => ({
      async *[Symbol.asyncIterator]() {
        for await (const message of prompt) {
          forks.push([options.resume, options.forkSession]);
          inputs.push(JSON.stringify(message.message.content));
          yield { type: 'result', subtype: 'success', is_error: false, result: 'ok',
            stop_reason: 'end_turn', session_id: 'synthetic', total_cost_usd: 0,
            usage: { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } };
        }
      },
      interrupt: () => Promise.resolve(),
      close() { /* synthetic */ },
    }),
  });
  const issuer = createTokenIssuer({ apiKey: 'fake', apiSecret: 'fake', url: 'ws://localhost' },
    { uuid: () => 'device', sign: () => 'synthetic' });
  const server = createServer(createHandler(backend, new SessionTracker(), nullLogger, issuer));
  try {
    const header = { name: 'Pear Orchard', aliases: [], group: 'Places', summary: 'Local farm' };
    const fact = 'Pear Orchard opens at dawn on Saturdays.';
    await memory.save({ id: 'orchard', tier: 'everyday', source: 'josh', header, facts: [fact] });
    await memory.save({ id: 'orchard', tier: 'private', source: 'josh', header,
      facts: ['Pear Orchard private canary.'] });
    await memory.save({ id: 'harbor', tier: 'everyday', source: 'josh',
      header: { ...header, name: 'Blue Harbor' }, facts: ['Blue Harbor history canary.'] });

    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    if (!address || typeof address === 'string') throw new Error('missing loopback address');
    const base = 'http://127.0.0.1:' + String(address.port) + '/v1/';
    async function post(path: string, body: string) {
      const response = await fetch(base + path,
        { method: 'POST', body });
      expect(response.status).toBe(200);
      return response.text();
    }

    expect(await post('voice/token', '{}')).toContain('android-device');
    const question = 'When does Pear Orchard open?';
    const request = voiceRequest('android-device', question);
    await post('conversation', request);
    expect(inputs[0]).toContain('dawn on Saturdays');
    await post('conversation', JSON.stringify({ session_id: 'ha-room', text: question,
      meta: { surface: 'home-assistant', user: 'josh', area: 'Kitchen', satellite_id: 'assist_satellite.kitchen',
        device_id: 'mic', room_state: '{"lights_on":1,"lights_known":2}' } }));
    expect(inputs[1]).toContain('dawn on Saturdays');
    expect(inputs[1]).toContain('1 of 2');
    const chat = (session_id: string) => post('conversation',
      JSON.stringify({ session_id, text: question, meta: { surface: 'chat' } }));
    await chat('chat-desktop');
    expect(inputs[2]).toContain('dawn on Saturdays');
    await chat('chat-desktop');
    expect(inputs[3]).not.toContain('dawn on Saturdays');

    const owner = { user: 'josh', voice_mode: 'normal', driving: false } as const;
    const resume = { ...owner, action: 'continue', sessionId: 'new-chat', surface: 'chat', question } as const;
    backend[topicDispatch]({ ...owner, sessionId: 'voice-android-device', surface: 'voice',
      action: 'bookmark', topic: 'Pear Orchard' });
    await expect(memory.forget('orchard', 'everyday', 'missing')).rejects.toThrow(/missing/);
    expect(backend[topicDispatch](resume).kind).toBe('continuation');
    await memory.forget('orchard', 'everyday', fact);
    expect(backend[topicDispatch](resume).kind).toBe('unavailable');
    await post('conversation', request);
    expect(inputs[4]).not.toContain('dawn on Saturdays');
    await chat('chat-fresh');
    expect(inputs[5]).not.toContain('dawn on Saturdays');
    expect(inputs).toHaveLength(6);
    expect(inputs.join('')).not.toContain('canary');

    await backend.closeSession('voice-android-device', { writeUp: true });
    expect(forks[6]).toEqual([undefined, undefined]);
    expect(inputs[6]).toContain('personal call');
    expect(inputs[6]).toContain(question);
    expect(inputs[6]).not.toMatch(/dawn on Saturdays|Synthetic card|Old question|canary/);
    await backend.closeSession('ha-room', { writeUp: true });
    expect(forks[7]).toEqual([undefined, undefined]);
    expect(inputs[7]).toContain('household speaker');
    expect(inputs[7]).toContain('Speaker identity is unknown and may change at each turn');
    expect(inputs[6]).not.toContain('Speaker identity is unknown');
    expect(inputs[7]).toContain(question);
    expect(inputs[7]).not.toMatch(/snapshot|1 of 2|dawn on Saturdays|canary/);
    await backend.closeSession('chat-desktop', { writeUp: true });
    expect(forks[8]).toEqual([undefined, undefined]);
    expect(inputs[8]).toContain(question);
    expect(inputs[8]).not.toMatch(/dawn on Saturdays|canary/);
    await expect(backend.converse({ sessionId: 'voice-android-device', text: question,
      meta: { surface: 'home-assistant', user: 'josh' } })).rejects.toThrow(/mismatched personal voice/);
  } finally {
    server.close();
    await backend.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
