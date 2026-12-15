import { execFileSync } from 'node:child_process';
import { expect, it } from 'vitest';
import { HouseChannel } from '../src/house-channel.ts';
import type { HouseAdmission } from '../src/house-session.ts';

const interactionId = '11111111-1111-4111-8111-111111111111';
const responseId = '22222222-2222-4222-8222-222222222222';
const admission: HouseAdmission = {
  interactionId, version: 'house-v1', room: `house-v1-${interactionId}`,
  sessionId: `voice-house-v1-${interactionId}`, participant: `adapter-${interactionId}`,
  satellite: 'sat', device: 'device', area: 'Kitchen',
  surface: 'home-assistant', approval: 'household',
};

function worker(code: string, input = ''): string {
  return execFileSync(process.env.HOUSE_CHECK_PYTHON ?? 'python3', ['-c', `
import sys
from uuid import UUID
from voice.house_channel import HouseChannel
from voice.house_contract import Admission, Approval, Cancel, Interaction, Response, Teardown
from voice.house_responses import Dispatch, Final
from voice.stream import TurnStream
i, r = UUID('${interactionId}'), UUID('${responseId}')
identity = Interaction(i, 'sat', 'device', 'Kitchen')
trusted = Admission(identity, identity.room, identity.participant, Approval.HOUSEHOLD)
codec = HouseChannel(trusted)
response = Response(i, r)
${code}
`], { input, encoding: 'utf8' });
}

it('house channel matches the worker projection and response identity', () => {
  const codec = new HouseChannel(admission);
  const controls = worker(`
for message in (Dispatch(trusted, Final(i, 1, 'café'), response), Cancel(i, r), Teardown(i)):
    sys.stdout.buffer.write(codec.encode(message))
`);
  expect(controls.trimEnd().split('\n').map(line => codec.decode(line + '\n'))).toStrictEqual([
    { kind: 'dispatch', interactionId, responseId, request: { admission, text: 'café' } },
    { kind: 'cancel', interactionId, responseId },
    { kind: 'teardown', interactionId },
  ]);
  const line = codec.encode(responseId, { kind: 'textDelta', text: 'yes\n✓' });
  expect(worker(`
event = codec.decode(sys.stdin.buffer.read(), response)
print(event.response.response_id)
print(*TurnStream().feed(event.wire))
`, line ?? '')).toBe(responseId + '\nyes\n✓\n');
});

it('house channel rejects malformed and foreign control messages', () => {
  const codec = new HouseChannel(admission);
  const cancel = { kind: 'cancel', interactionId, responseId };
  const dispatch = { ...cancel, kind: 'dispatch', request: { admission, text: 'hello' } };
  for (const message of [
    { ...cancel, interactionId: responseId }, { ...cancel, responseId: 'bad' },
    { ...cancel, responseId: '00000000-0000-0000-0000-000000000000' },
    { ...cancel, kind: 'teardown' }, { kind: 'teardown', interactionId: responseId },
    { ...dispatch, request: { admission, text: ' ' } },
    { ...dispatch, request: { ...dispatch.request, admission: { ...admission, area: 'Hall' } } },
    { ...dispatch, meta: {} }, { kind: 'cancel', interactionId },
  ]) expect(() => codec.decode(JSON.stringify(message) + '\n')).toThrow();
  const line = JSON.stringify(cancel);
  expect(() => codec.decode(line)).toThrow();
  expect(() => codec.decode(line.replace('{', '{"kind":"dispatch",') + '\n')).toThrow();
  expect(() => new HouseChannel({ ...admission, room: 'house-v1-other' })).toThrow();
});
