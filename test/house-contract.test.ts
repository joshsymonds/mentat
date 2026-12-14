import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { expect, it } from 'vitest';
import { isReservedHouseSession, type HouseAdmission, type HouseDispatch } from '../src/house-session.ts';

const id = '11111111-1111-4111-8111-111111111111';

it('reserved house session contract', () => {
  for (const suffix of [id, '', 'malformed']) {
    expect(isReservedHouseSession(`voice-house-v1-${suffix}`)).toBe(true);
  }
  for (const prefix of ['ha-', 'voice-android-', 'house-v1-', 'chat-voice-house-v1-']) {
    expect(isReservedHouseSession(prefix + id)).toBe(false);
  }
});

it('adapter and worker admission projection agree', () => {
  const admission: HouseAdmission = {
    version: 'house-v1',
    interactionId: id,
    room: `house-v1-${id}`,
    participant: `adapter-${id}`,
    sessionId: `voice-house-v1-${id}`,
    satellite: 'sat-1',
    device: 'device-1',
    area: 'Kitchen',
    surface: 'home-assistant',
    approval: 'household',
  };
  const dispatch: HouseDispatch = { admission, text: 'Lights on' };
  const output = execFileSync(fileURLToPath(new URL('../voice/house_contract.py', import.meta.url)), { encoding: 'utf8' });
  expect(JSON.parse(output)).toStrictEqual(dispatch.admission);
});
