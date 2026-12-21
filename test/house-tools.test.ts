import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { InMemoryTransport } from '@modelcontextprotocol/sdk/inMemory.js';
import { afterEach, expect, it, vi } from 'vitest';

import { DeviceRegistry } from '../src/devices.ts';
import { houseTools } from '../src/house-tools.ts';
import { nullLogger } from '../src/log.ts';
import { householdDenial, type TurnContext } from '../src/policy.ts';

afterEach(() => { vi.unstubAllEnvs(); });

async function setup(phone = false) {
  vi.stubEnv('HA_MCP_TOKEN', 'fixture');
  const token = '1'.repeat(64);
  const devices = new DeviceRegistry([{ kind: 'phone', id: 'one', owner: 'josh', token }], nullLogger);
  const dispatch = vi.spyOn(devices.bridge('one'), 'dispatch').mockResolvedValue({ detail: 'started' });
  const home = vi.fn((_url: string | URL, _init?: RequestInit) =>
    Promise.resolve(Response.json({ ok: true, detail: 'accepted' })));
  const sessionId = phone ? 'voice-android-22222222-2222-4222-8222-222222222222' : 'voice-house-v1-a';
  if (phone) {
    const device = devices.authenticate('Bearer ' + token);
    if (!device) throw Error('fixture');
    devices.bind(sessionId, device, true);
  }
  const turn: TurnContext = { sessionId, meta: phone ?
    { surface: 'voice', user: 'josh', voice_mode: 'normal' } :
    { surface: 'home-assistant', satellite: 'assist_satellite.room' } };
  const context: { current: TurnContext | null } = { current: turn };
  const config = houseTools(context, devices, home);
  const [front, back] = InMemoryTransport.createLinkedPair();
  const client = new Client({ name: 'test', version: '1' });
  await config.instance.connect(back);
  await client.connect(front);
  const call = (name: string, args: Record<string, unknown>) => client.callTool({ name, arguments: args });
  return { context, home, call, dispatch, devices, client, turn };
}

it('makes tools available only on a live turn and confines movement to the approval script', async () => {
  const { context, home, call, dispatch, client, turn } = await setup();
  try {
    expect(householdDenial('home-assistant', 'mcp__house__house_openings')).toBeUndefined();
    expect(householdDenial('home-assistant', 'mcp__house__open_cover')).toBeTruthy();
    context.current = null;
    expect((await call('request_garage_door', { direction: 'open' })).isError).toBe(true);
    context.current = turn;
    expect((await call('request_garage_door', { direction: 'toggle' })).isError).toBe(true);
    expect(home).not.toHaveBeenCalled();
    home.mockResolvedValueOnce(Response.json({ service_response: { status: 'Waiting for approval' } }));
    const result = await call('request_garage_door', { direction: 'close' });
    expect(JSON.stringify(result.content)).toContain('Waiting for approval');
    expect(home).toHaveBeenCalledExactlyOnceWith(
      'http://127.0.0.1:8123/api/services/script/request_garage_door?return_response',
      expect.objectContaining({ body: '{"direction":"close"}', redirect: 'error' }));
    await call('request_garage_door', { direction: 'close' });
    expect(home).toHaveBeenCalledTimes(1);
    expect(dispatch).not.toHaveBeenCalled();
  } finally { await client.close(); }
});

it('uses a fixed entertainment target, refuses incomplete arguments, never retries uncertain writes', async () => {
  const { call, home, client } = await setup();
  try {
    expect((await call('entertainment', { action: 'tv' })).isError).toBe(true);
    expect(home).not.toHaveBeenCalled();
    home.mockRejectedValueOnce(Error('sensitive detail'));
    const request = { action: 'tv', source: 'Steam Machine' };
    const failed = await call('entertainment', request);
    expect(failed.isError).toBe(true);
    expect(JSON.stringify(failed.content)).not.toContain('sensitive detail');
    await call('entertainment', request);
    expect(home).toHaveBeenCalledExactlyOnceWith('http://127.0.0.1:8123/api/mentat/entertainment',
      expect.objectContaining({ body: JSON.stringify(request) }));
  } finally { await client.close(); }
});

it('derives timer destination from the trusted room and refuses an ambiguous duration', async () => {
  const { call, home, dispatch, client } = await setup();
  try {
    expect((await call('manage_timer', { operation: 'update', seconds: 3, deltaSeconds: 4 })).isError).toBe(true);
    expect(home).not.toHaveBeenCalled();
    await call('manage_timer', { operation: 'start', seconds: 600 });
    expect(home).toHaveBeenCalledExactlyOnceWith('http://127.0.0.1:8123/api/mentat/room_timer',
      expect.objectContaining({ body: JSON.stringify({ operation: 'start', seconds: 600, satellite: 'assist_satellite.room' }) }));
    expect(dispatch).not.toHaveBeenCalled();
  } finally { await client.close(); }
});

it('keeps device timers on the calling device and revokes tools when a call ends', async () => {
  const { call, home, dispatch, client, devices, turn } = await setup(true);
  try {
    await call('manage_timer', { operation: 'start', seconds: 600 });
    expect(dispatch).toHaveBeenCalledExactlyOnceWith({ kind: 'manage_timer', operation: 'start', seconds: 600 });
    devices.release(turn.sessionId);
    expect((await call('house_openings', {})).isError).toBe(true);
    expect(home).not.toHaveBeenCalled();
  } finally { await client.close(); devices.close(); }
});

it('uses typed actions for exposed devices without replaying any spoken sentence', async () => {
  const { call, home, client, devices } = await setup(true);
  try {
    expect((await call('home_devices', { action: 'on', entities: ['cover.garage_door'] })).isError).toBe(true);
    expect(home).not.toHaveBeenCalled();
    await call('home_devices', { action: 'on', entities: ['light.kitchen'] });
    expect(home).toHaveBeenCalledExactlyOnceWith('http://127.0.0.1:8123/api/mentat/home_devices',
      expect.objectContaining({ body: JSON.stringify({ action: 'on', entities: ['light.kitchen'] }) }));
  } finally { await client.close(); devices.close(); }
});

it('returns only known timer failures and validated matches to the model', async () => {
  const { call, dispatch, client, devices } = await setup(true);
  try {
    const timers = [{ id: 'a', remainingSeconds: 20, label: 'tea' }];
    for (const reason of ['exact alarm permission required', 'alarm volume is muted', 'ambiguous']) {
      dispatch.mockRejectedValueOnce(Error(JSON.stringify({ error: reason, timers, operation: 'cancel' })));
      const result = await call('manage_timer', { operation: 'cancel', label: reason });
      expect(result.isError).toBe(true);
      expect(JSON.stringify(result.content)).toContain(reason);
      if (reason === 'ambiguous') expect(JSON.stringify(result.content)).toContain('tea');
    }
    dispatch.mockRejectedValueOnce(Error('private device detail'));
    const unknown = await call('manage_timer', { operation: 'list' });
    expect(JSON.stringify(unknown.content)).toContain('Outcome unknown');
    expect(JSON.stringify(unknown.content)).not.toContain('private');
  } finally { await client.close(); devices.close(); }
});
