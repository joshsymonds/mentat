import { getEventListeners } from 'node:events';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { WakeArbiter } from '../src/wake.ts';

function id(n: number): string {
  return `abcdef01-2345-4678-9abc-${n.toString(16).padStart(12, '0')}`;
}

function phone(n: number, confidence = 0.5, active = false, headset = false) {
  return { id: id(n), confidence, active, headset };
}

function satellite(n: number, name = 'office', confidence = 0.5) {
  return { ...phone(n, confidence), satellite: `assist_satellite.${name}` };
}

function decision(n: number, won = false) {
  return { id: id(n), won };
}

describe('WakeArbiter', () => {
  let arbiter: WakeArbiter;

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date', 'performance', 'setTimeout', 'clearTimeout'] });
    arbiter = new WakeArbiter();
  });

  afterEach(() => {
    arbiter.close();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it.each([false, true])('chooses the best signal even if the satellite arrives late, wins=%s', async wins => {
    const headset = arbiter.claim('a', 'phone', { ...phone(1, 1, true, true), quality: 51 });
    const idle = arbiter.claim('b', 'phone', { ...phone(2, 0.2), quality: 89 });
    vi.advanceTimersByTime(475);
    const ha = arbiter.claim('ha', 'satellite', { ...satellite(3, 'kitchen', 1), quality: wins ? 90 : 88 });
    const den = arbiter.claim('ha', 'satellite', { ...satellite(4, 'den', 1), quality: 32 });
    vi.advanceTimersByTime(125);
    expect(await Promise.all([headset, idle, ha, den])).toEqual([
      decision(1), decision(2, !wins), decision(3, wins), decision(4),
    ]);
    expect(arbiter.consume('b', id(2))).toBe(!wins);
    expect(arbiter.consume('b', id(2))).toBe(false);
  });

  it('prefers measured audio to an unscored legacy client and breaks true ties by activity', async () => {
    const claims = [
      arbiter.claim('a', 'phone', phone(1, 1, true, true)),
      arbiter.claim('ha', 'satellite', { ...satellite(2), quality: 70 }),
      arbiter.claim('b', 'phone', { ...phone(3, 0.6, true), quality: 70 }),
    ];
    vi.advanceTimersByTime(600);
    expect(await Promise.all(claims)).toEqual([decision(1), decision(2), decision(3, true)]);
  });

  it('rejects invalid measurements on both surfaces', async () => {
    for (const quality of [-1, 101, NaN, Infinity, 0.5, '90', true, undefined, null]) {
      await expect(arbiter.claim('a', 'phone', { ...phone(1), quality })).rejects.toThrow();
      await expect(arbiter.claim('ha', 'satellite', { ...satellite(2), quality })).rejects.toThrow();
    }
  });

  it('collects for a fixed 600 ms and picks a headset over an active phone', async () => {
    const first = arbiter.claim('alpha', 'phone', phone(1, 1, true));
    const settled = vi.fn();
    void first.then(settled);
    await vi.advanceTimersByTimeAsync(599);
    expect(settled).not.toHaveBeenCalled();
    const last = arbiter.claim('beta', 'phone', phone(2, 0, false, true));
    expect(vi.getTimerCount()).toBe(1);
    expect(arbiter.consume('beta', id(2))).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(settled).toHaveBeenCalledWith(decision(1));
    await expect(last).resolves.toEqual(decision(2, true));
    expect(arbiter.consume('alpha', id(1))).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('ranks an active phone over HA even when HA reports both flags', async () => {
    const ha = arbiter.claim('ha', 'satellite', { ...satellite(1, 'a', 1), active: true, headset: true });
    const active = arbiter.claim('z', 'phone', phone(2, 0, true));
    vi.advanceTimersByTime(600);
    expect(await Promise.all([ha, active])).toEqual([decision(1), decision(2, true)]);
  });

  it('ranks HA over idle phones and breaks HA ties by entity within one group', async () => {
    const claims = [
      arbiter.claim('ha', 'satellite', satellite(1, 'z', 0.1)),
      arbiter.claim('assist_satellite.b', 'phone', phone(2, 1)),
      arbiter.claim('ha', 'satellite', satellite(3, 'b', 0.1)),
      arbiter.claim('ha', 'satellite', satellite(4, 'a', 0)),
    ];
    vi.advanceTimersByTime(600);
    expect(await Promise.all(claims)).toEqual([decision(1), decision(2), decision(3, true), decision(4)]);
    expect(arbiter.consume('ha', id(3))).toBe(false);
    expect(arbiter.consume('assist_satellite.b', id(3))).toBe(false);
    await expect(arbiter.claim('new', 'phone', phone(5))).resolves.toEqual(decision(5));
  });

  it.each([false, true])('uses confidence then stable phone ID, reversed=%s', async reversed => {
    const entries = [
      { device: 'a', body: phone(1, 0.6) },
      { device: 'z', body: phone(2, 0.7) },
      { device: 'b', body: phone(3, 0.7) },
    ];
    if (reversed) entries.reverse();
    const claims = entries.map(({ device, body }) => arbiter.claim(device, 'phone', body));
    vi.advanceTimersByTime(600);
    const results = await Promise.all(claims);
    expect(results.filter(result => result.won)).toEqual([decision(3, true)]);
  });

  it('snapshots inputs and accepts one entry per device without upgrades or duplicate wins', async () => {
    const body = phone(1);
    const first = arbiter.claim('a', 'phone', body);
    const other = arbiter.claim('b', 'phone', phone(2, 1));
    const duplicates = [
      arbiter.claim('b', 'phone', phone(2, 1)),
      arbiter.claim('c', 'phone', phone(2, 1, true)),
      arbiter.claim('ha', 'satellite', satellite(2)),
      arbiter.claim('a', 'phone', phone(3, 1, true)),
    ];
    Object.assign(body, phone(4, 1, true, true));
    vi.advanceTimersByTime(600);
    expect(await Promise.all([first, other, ...duplicates])).toEqual([
      decision(1), decision(2, true), decision(2), decision(2), decision(2), decision(3),
    ]);
    expect(arbiter.consume('c', id(2))).toBe(false);
    expect(arbiter.consume('b', id(2))).toBe(true);
    vi.advanceTimersByTime(60_000);
    for (const n of [1, 2, 3]) {
      await expect(arbiter.claim('b', 'phone', phone(n))).resolves.toEqual(decision(n));
    }
    expect(arbiter.consume('b', id(2))).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('suppresses late arrivals for 2 s from decision, without extending cooldown', async () => {
    const first = arbiter.claim('a', 'phone', phone(1));
    vi.advanceTimersByTime(600);
    await expect(first).resolves.toEqual(decision(1, true));
    vi.advanceTimersByTime(1_999);
    await expect(arbiter.claim('a', 'phone', phone(1))).resolves.toEqual(decision(1));
    await expect(arbiter.claim('b', 'phone', phone(2, 1, true))).resolves.toEqual(decision(2));
    expect(vi.getTimerCount()).toBe(0);
    vi.advanceTimersByTime(1);
    await expect(arbiter.claim('b', 'phone', phone(2))).resolves.toEqual(decision(2));
    const next = arbiter.claim('a', 'phone', phone(3));
    vi.advanceTimersByTime(600);
    await expect(next).resolves.toEqual(decision(3, true));
    expect(arbiter.consume('a', id(1))).toBe(true);
    expect(arbiter.consume('a', id(3))).toBe(true);
  });

  it('excludes a late request even when the collection timer is overdue', async () => {
    const first = arbiter.claim('a', 'phone', phone(1));
    vi.spyOn(performance, 'now').mockReturnValue(650);
    const late = arbiter.claim('b', 'phone', phone(2, 1, true));
    expect(vi.getTimerCount()).toBe(0);
    expect(await Promise.all([first, late])).toEqual([decision(1, true), decision(2)]);
  });

  it('keeps collecting if the timer fires just before the monotonic deadline', async () => {
    const first = arbiter.claim('a', 'phone', phone(1));
    const clock = vi.spyOn(performance, 'now').mockReturnValue(599.75);
    vi.advanceTimersByTime(600);
    expect(vi.getTimerCount()).toBe(1);
    const second = arbiter.claim('b', 'phone', phone(2, 1));
    clock.mockReturnValue(600.75);
    vi.advanceTimersByTime(1);
    expect(await Promise.all([first, second])).toEqual([decision(1), decision(2, true)]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('checks the exact phone and burns the grant once across concurrent token requests', async () => {
    const result = arbiter.claim('a', 'phone', phone(1));
    vi.advanceTimersByTime(600);
    await result;
    expect(arbiter.consume('a', id(1).toUpperCase())).toBe(false);
    expect(arbiter.consume('b', id(1))).toBe(false);
    vi.advanceTimersByTime(4_999);
    const requests = Array.from({ length: 8 }, () =>
      Promise.resolve().then(() => arbiter.consume('a', id(1))));
    expect((await Promise.all(requests)).filter(Boolean)).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('expires a phone grant at exactly 5 s after the decision despite wall clock changes', async () => {
    const result = arbiter.claim('a', 'phone', phone(1));
    vi.advanceTimersByTime(600);
    await result;
    vi.setSystemTime(0);
    vi.advanceTimersByTime(5_000);
    expect(arbiter.consume('a', id(1))).toBe(false);
    await expect(arbiter.claim('a', 'phone', phone(1))).resolves.toEqual(decision(1));
  });

  it('withdraws a disconnected favorite and removes both abort listeners at settlement', async () => {
    const a = new AbortController();
    const b = new AbortController();
    const favorite = arbiter.claim('a', 'phone', phone(1, 1, true), a.signal);
    vi.advanceTimersByTime(550);
    const fallback = arbiter.claim('b', 'phone', phone(2), b.signal);
    a.abort();
    await expect(favorite).resolves.toEqual(decision(1));
    expect(getEventListeners(a.signal, 'abort')).toHaveLength(0);
    vi.advanceTimersByTime(50);
    expect(getEventListeners(b.signal, 'abort')).toHaveLength(0);
    b.abort(); // HTTP response closed after the decision
    await expect(fallback).resolves.toEqual(decision(2, true));
    expect(arbiter.consume('a', id(1))).toBe(false);
    expect(arbiter.consume('b', id(2))).toBe(true);
  });

  it('checks cancellation even if another abort listener triggers the overdue decision', async () => {
    const controller = new AbortController();
    const claims: Promise<{ id: string; won: boolean }>[] = [];
    controller.signal.addEventListener('abort', () => {
      claims.push(arbiter.claim('late', 'phone', phone(3, 1, true)));
    });
    claims.push(arbiter.claim('a', 'phone', phone(1, 1, true), controller.signal));
    claims.push(arbiter.claim('b', 'phone', phone(2)));
    vi.spyOn(performance, 'now').mockReturnValue(600);
    controller.abort();
    expect(await Promise.all(claims)).toEqual([decision(1), decision(2, true), decision(3)]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('clears an abandoned round without a cooldown and never replays cancelled IDs', async () => {
    const controller = new AbortController();
    const first = arbiter.claim('a', 'phone', phone(1), controller.signal);
    vi.advanceTimersByTime(599);
    controller.abort();
    await expect(first).resolves.toEqual(decision(1));
    await expect(arbiter.claim('a', 'phone', phone(2), controller.signal)).resolves.toEqual(decision(2));
    expect(vi.getTimerCount()).toBe(0);
    await expect(arbiter.claim('a', 'phone', phone(1))).resolves.toEqual(decision(1));
    await expect(arbiter.claim('a', 'phone', phone(2))).resolves.toEqual(decision(2));
    const retry = arbiter.claim('a', 'phone', phone(3));
    vi.advanceTimersByTime(600);
    await expect(retry).resolves.toEqual(decision(3, true));
  });

  it('closes idempotently, drains waiters, revokes grants and denies future claims', async () => {
    const first = arbiter.claim('a', 'phone', phone(1));
    vi.advanceTimersByTime(2_600);
    await expect(first).resolves.toEqual(decision(1, true));
    const controller = new AbortController();
    const phoneClaim = arbiter.claim('a', 'phone', phone(2), controller.signal);
    const haClaim = arbiter.claim('ha', 'satellite', satellite(3));
    vi.advanceTimersByTime(599);
    arbiter.close();
    arbiter.close();
    expect(getEventListeners(controller.signal, 'abort')).toHaveLength(0);
    expect(vi.getTimerCount()).toBe(0);
    expect(await Promise.all([phoneClaim, haClaim])).toEqual([decision(2), decision(3)]);
    expect(arbiter.consume('a', id(1))).toBe(false);
    expect(arbiter.consume('a', id(2))).toBe(false);
    await expect(arbiter.claim('a', 'phone', phone(4))).resolves.toEqual(decision(4));
    expect(vi.getTimerCount()).toBe(0);
  });

  it('bounds waiters, leaves room after cancellation and protects accepted contenders', async () => {
    const controller = new AbortController();
    const first = arbiter.claim('a', 'phone', phone(1), controller.signal);
    const others = Array.from({ length: 63 }, (_, i) =>
      arbiter.claim(String(i), 'phone', phone(i + 2)));
    const overflow = arbiter.claim('extra', 'phone', phone(65, 1, true, true));
    controller.abort();
    const replacement = arbiter.claim('b', 'phone', phone(66, 1, true));
    expect(vi.getTimerCount()).toBe(1);
    vi.advanceTimersByTime(600);
    const results = await Promise.all([first, ...others, overflow, replacement]);
    expect(results.filter(result => result.won)).toEqual([decision(66, true)]);
    vi.advanceTimersByTime(2_000);
    await expect(arbiter.claim('extra', 'phone', phone(65))).resolves.toEqual(decision(65));
  });

  it('fails closed on ID exhaustion without evicting a replay guard or a live grant', async () => {
    const first = arbiter.claim('a', 'phone', phone(1));
    vi.advanceTimersByTime(600);
    await first;
    for (let n = 2; n <= 131_072; n++) await arbiter.claim('a', 'phone', phone(n));
    vi.advanceTimersByTime(2_000);
    await expect(arbiter.claim('a', 'phone', phone(131_073))).rejects.toThrow(/capacity/);
    await expect(arbiter.claim('a', 'phone', phone(1))).resolves.toEqual(decision(1));
    expect(arbiter.consume('a', id(1))).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('rejects malformed claims and untrusted identity fields before reserving IDs', async () => {
    const base = phone(1);
    const invalid: unknown[] = [
      null, undefined, 1, 'claim', [], [base], {}, { id: id(1) },
      { ...base, id: 1 }, { ...base, id: id(1).toUpperCase() },
      { ...base, id: id(1).replace('-4', '-1') }, { ...base, id: id(1).replace('-9', '-c') },
      { ...base, id: id(1) + '\n' }, { ...base, id: id(1).slice(1) },
      ...[-0.01, 1.01, NaN, Infinity, '1', true, null].map(confidence => ({ ...base, confidence })),
      { ...base, active: 1 }, { ...base, headset: 'false' }, { ...base, headset: undefined },
      { ...base, kind: 'phone' }, { ...base, device: 'b' }, { ...base, owner: true },
      { ...base, satellite: undefined }, satellite(1), { ...base, ['__proto__']: {} },
      Object.create(base) as unknown,
    ];
    for (const body of invalid) {
      await expect(arbiter.claim('a', 'phone', body)).rejects.toThrow(TypeError);
    }
    for (const device of ['', ' ', ' a', 'a\n', 'a'.repeat(257)]) {
      await expect(arbiter.claim(device, 'phone', base)).rejects.toThrow(TypeError);
    }
    await expect(arbiter.claim('a', 'other' as 'phone', base)).rejects.toThrow(TypeError);
    expect(vi.getTimerCount()).toBe(0);
    const valid = arbiter.claim('a', 'phone', base);
    vi.advanceTimersByTime(600);
    await expect(valid).resolves.toEqual(decision(1, true));
  });

  it('requires a bounded HA satellite entity and exactly the shared claim fields', async () => {
    const base = phone(1);
    for (const name of [
      null, 1, '', 'office', 'light.office', 'assist_satellite.', 'assist_satellite.Lab',
      'assist_satellite.a.b', 'assist_satellite.a/b', 'assist_satellite.' + 'x'.repeat(256),
    ]) {
      await expect(arbiter.claim('ha', 'satellite', { ...base, satellite: name })).rejects.toThrow(TypeError);
    }
    for (const body of [base, { ...satellite(1), owner: true }, { ...satellite(1), active: 0 }]) {
      await expect(arbiter.claim('ha', 'satellite', body)).rejects.toThrow(TypeError);
    }
    expect(vi.getTimerCount()).toBe(0);
  });
});
