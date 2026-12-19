import { EventEmitter } from 'node:events';
import type { ServerResponse } from 'node:http';

import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';

import { type Device, DeviceRegistry } from '../src/devices.ts';
import { nullLogger } from '../src/log.ts';
import type { PhoneBridge } from '../src/phone.ts';

const first = { id: 'phone-1', kind: 'phone', owner: 'josh', token: 'a'.repeat(64) };
const second = { id: 'phone_2', kind: 'phone', owner: 'justin', token: 'b'.repeat(64) };
const house = { id: 'ha', kind: 'satellite', owner: 'household', token: 'c'.repeat(64) };
const session = 'voice-android-abcdef01-2345-4678-89ab-cdef01234567';
const other = 'voice-android-abcdef01-2345-4678-b9ab-cdef01234567';
const hour = 3_600_000;

function registry() {
  const devices = new DeviceRegistry([first, second, house], nullLogger);
  onTestFinished(() => { devices.close(); });
  return devices;
}

function login(devices: DeviceRegistry, token = first.token): Device {
  const device = devices.authenticate(`Bearer ${token}`);
  if (!device) throw new Error('synthetic device missing');
  return device;
}

function connect(bridge: PhoneBridge) {
  const commands: { id: string; kind: string }[] = [];
  const stream = Object.assign(new EventEmitter(), {
    destroyed: false,
    writeHead: vi.fn(),
    flushHeaders: vi.fn(),
    end: vi.fn(),
    write(chunk: string) {
      commands.push(JSON.parse(chunk) as { id: string; kind: string });
      return true;
    },
  });
  bridge.attach(stream as unknown as ServerResponse);
  return { stream, commands };
}

afterEach(() => {
  vi.useRealTimers();
});

describe('device credentials', () => {
  it('rejects malformed entries, unsupported ownership, extra fields and duplicates', () => {
    const invalid: unknown[] = [
      undefined, null, {}, [], JSON.stringify([first]), [null], [[first]],
      [{ id: first.id, kind: first.kind, owner: first.owner }],
      [{ ...first, owner: 'household' }], [{ ...house, owner: 'justin' }],
      [{ ...first, kind: 'desktop' }], [{ ...first, owner: 'guest' }],
      [{ ...first, [first.token]: true }],
      [first, { ...house, id: first.id }], [first, { ...second, token: first.token }],
    ];
    for (const id of ['', 'A', '_a', 'a/b', 'a.b', 'a ', 'a\n', 'x'.repeat(33), 3]) {
      invalid.push([{ ...first, id }]);
    }
    for (const token of [null, 42, 'a'.repeat(63), 'a'.repeat(65), 'A'.repeat(64), 'g'.repeat(64)]) {
      invalid.push([{ ...first, token }]);
    }
    const log = vi.fn();
    for (const config of invalid) {
      expect(() => new DeviceRegistry(config, { info: log, warn: log, error: log }))
        .toThrow(/^(invalid|duplicate) device configuration$/);
    }
    expect(log).not.toHaveBeenCalled();
  });

  it('bounds the number of configured devices', () => {
    const config = Array.from({ length: 65 }, (_, i) => ({
      ...first, id: `phone-${String(i)}`, token: i.toString(16).padStart(64, '0'),
    }));
    expect(() => new DeviceRegistry(config, nullLogger)).toThrow('invalid device configuration');
    new DeviceRegistry(config.slice(1), nullLogger).close();
  });

  it('accepts only the exact bearer header and snapshots credential-free identities', () => {
    const config = { ...first };
    const devices = new DeviceRegistry([config, second, house], nullLogger);
    onTestFinished(() => { devices.close(); });
    config.owner = second.owner;
    config.token = second.token;
    for (const { id, kind, owner, token } of [first, second, house]) {
      const device = login(devices, token);
      expect(device).toStrictEqual({ id, kind, owner });
      expect(Object.isFrozen(device)).toBe(true);
      expect(login(devices, token)).toBe(device);
    }
    const { token } = first;
    for (const header of [
      undefined, '', token, `Basic ${token}`, `bearer ${token}`, `Bearer  ${token}`,
      `Bearer ${token}\n`, `Bearer ${token}, Bearer ${second.token}`, `Bearer ${token.toUpperCase()}`,
      `Bearer ${'d'.repeat(64)}`, `Bearer ${token} owner=justin`,
    ]) expect(devices.authenticate(header)).toBeUndefined();
    expect(() => devices.bridge(house.id)).toThrow(/^unknown phone$/);
    expect(() => devices.bridge(token)).toThrow(/^unknown phone$/);
  });
});

describe('trusted phone routing', () => {
  it('requires a registered phone identity and a canonical Android voice UUIDv4', () => {
    const devices = registry();
    const phone = login(devices);
    const rejected: Device[] = [
      login(devices, house.token), login(registry()), { ...phone }, { ...phone, owner: 'justin' },
      { ...phone, id: 'missing' },
    ];
    for (const device of rejected) expect(() => devices.bind(session, device)).toThrow();
    for (const id of [
      first.token, 'voice-android-', session.slice(6), session.replace('android', 'house-v1'),
      session.replace('abc', 'ABC'), session.replace('-4678', '-5678'),
      session.replace('-89ab', '-c9ab'), session + '\n', session + '0',
    ]) expect(() => devices.bind(id, phone)).toThrow(/^invalid phone session$/);
    expect(devices.forSession(session)).toBeUndefined();
  });

  it('keeps routes separate from bearer tokens and revokes both lookups on release', () => {
    const devices = registry();
    const one = login(devices);
    const two = login(devices, second.token);
    const route = devices.bind(session, one);
    const another = devices.bind(other, two);
    expect(route).toMatch(/^[0-9a-f]{64}$/);
    expect(route).not.toBe(another);
    expect(devices.authenticate(`Bearer ${route}`)).toBeUndefined();
    expect(devices.forRoute(first.token)).toBeUndefined();
    expect(devices.forRoute(`Bearer ${route}`)).toBeUndefined();
    expect(() => devices.bind(session, one)).toThrow();
    expect(() => devices.bind(session, two)).toThrow();
    const binding = devices.forSession(session);
    expect(binding).toStrictEqual({ device: one, route });
    if (!binding) throw new Error('missing binding');
    binding.device = two;
    binding.route = another;
    expect(devices.forRoute(route)).toBe(one);
    expect(devices.forSession(session)?.route).toBe(route);
    devices.release(session);
    devices.release(session);
    expect(devices.forSession(session)).toBeUndefined();
    expect(devices.bind(session, two)).not.toBe(route);
    expect(devices.forRoute(route)).toBeUndefined();
    expect(devices.forRoute(another)).toBe(two);
  });

  it('expires both ways at one hour even without a timer tick or after recent access', () => {
    vi.useFakeTimers({ now: 0 });
    const devices = registry();
    const phone = login(devices);
    const route = devices.bind(session, phone);
    const another = devices.bind(other, phone);
    vi.setSystemTime(hour - 1);
    expect(devices.forRoute(route)).toBe(phone);
    expect(devices.forSession(other)?.route).toBe(another);
    vi.setSystemTime(hour);
    expect(devices.forRoute(route)).toBeUndefined();
    expect(devices.forSession(other)).toBeUndefined();
    expect(devices.forSession(session)).toBeUndefined();
    expect(devices.forRoute(another)).toBeUndefined();
    expect(devices.bind(session, phone)).not.toBe(route);
  });

  it('cancels the old expiry when a session is released and rebound', () => {
    vi.useFakeTimers();
    const devices = registry();
    devices.bind(session, login(devices));
    vi.advanceTimersByTime(1000);
    devices.release(session);
    const phone = login(devices, second.token);
    const route = devices.bind(session, phone);
    expect(vi.getTimerCount()).toBe(1);
    vi.advanceTimersByTime(hour - 1000);
    expect(devices.forRoute(route)).toBe(phone);
    vi.advanceTimersByTime(1000);
    expect(vi.getTimerCount()).toBe(0);
    expect(devices.forSession(session)).toBeUndefined();
    expect(devices.forRoute(route)).toBeUndefined();
  });

  it('reclaims expired capacity without evicting live calls', () => {
    vi.useFakeTimers({ now: 0 });
    const devices = registry();
    const phone = login(devices);
    const route = devices.bind(session, phone);
    vi.setSystemTime(1);
    for (let i = 0; i < 255; i++) {
      devices.bind(session.slice(0, -4) + i.toString(16).padStart(4, '0'), phone);
    }
    expect(() => devices.bind(other, phone)).toThrow('phone session limit reached');
    expect(devices.forRoute(route)).toBe(phone);
    vi.setSystemTime(hour);
    expect(devices.forRoute(devices.bind(other, phone))).toBe(phone);
    expect(devices.forRoute(route)).toBeUndefined();
    expect(() => devices.bind(session, phone)).toThrow('phone session limit reached');
  });
});

describe('phone command isolation', () => {
  it('preserves pending results across replacement and ignores cross-phone completions', async () => {
    const devices = registry();
    const one = devices.bridge(first.id);
    const two = devices.bridge(second.id);
    const old = connect(one);
    const peer = connect(two);
    const a = one.dispatch({ kind: 'location' });
    const b = two.dispatch({ kind: 'timer', seconds: 10 });
    expect(old.commands.map(c => c.kind)).toEqual(['location']);
    expect(peer.commands.map(c => c.kind)).toEqual(['timer']);
    const next = connect(devices.bridge(first.id));
    expect(old.stream.end).toHaveBeenCalledOnce();
    old.stream.emit('close');
    expect(peer.stream.end).not.toHaveBeenCalled();
    expect(next.commands).toEqual([]);
    const idA = old.commands[0]?.id;
    const idB = peer.commands[0]?.id;
    if (!idA || !idB) throw new Error('missing command');
    const resultA = { id: idA, status: 'ok', detail: 'located' } as const;
    const resultB = { id: idB, status: 'ok', detail: 'started' } as const;
    expect(two.complete(resultA)).toBe(false);
    expect(one.complete(resultB)).toBe(false);
    expect(two.complete(resultB)).toBe(true);
    expect(devices.bridge(first.id).complete(resultA)).toBe(true);
    expect(one.complete(resultA)).toBe(false);
    await expect(a).resolves.toEqual({ detail: 'located' });
    await expect(b).resolves.toEqual({ detail: 'started' });
    const c = one.dispatch({ kind: 'conversations', limit: 1 });
    expect(next.commands.map(command => command.kind)).toEqual(['conversations']);
    devices.close();
    await expect(c).rejects.toThrow('phone offline');
  });

  it('bounds each phone independently and shuts down all streams, commands and routes', async () => {
    vi.useFakeTimers();
    const devices = registry();
    const phone = login(devices);
    const route = devices.bind(session, phone);
    const one = devices.bridge(first.id);
    const two = devices.bridge(second.id);
    const a = connect(one);
    const b = connect(two);
    const pending = Array.from({ length: 64 }, () => one.dispatch({ kind: 'location' }));
    await expect(one.dispatch({ kind: 'location' })).rejects.toThrow('phone busy');
    expect(a.commands).toHaveLength(64);
    pending.push(two.dispatch({ kind: 'location' }));
    expect(b.commands).toHaveLength(1);
    const id = a.commands[0]?.id;
    if (!id) throw new Error('missing command');
    expect(one.complete({ id, status: 'ok', detail: 'located' })).toBe(true);
    await expect(pending.shift()).resolves.toEqual({ detail: 'located' });
    pending.push(one.dispatch({ kind: 'location' }));
    expect(a.commands).toHaveLength(65);
    const rejected = Promise.all(pending.map(async command => {
      await expect(command).rejects.toThrow('phone offline');
    }));
    devices.close();
    devices.close();
    await rejected;
    expect(a.stream.end).toHaveBeenCalledOnce();
    expect(b.stream.end).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
    expect(devices.authenticate(`Bearer ${first.token}`)).toBeUndefined();
    expect(devices.forRoute(route)).toBeUndefined();
    expect(devices.forSession(session)).toBeUndefined();
    expect(() => devices.bind(session, phone)).toThrow();
    expect(() => devices.bridge(first.id)).toThrow();
  });
});
