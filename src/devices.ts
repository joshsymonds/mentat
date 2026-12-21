import { createHash, randomBytes } from 'node:crypto';

import { z } from 'zod';

import type { Logger } from './log.ts';
import { PhoneBridge, type PhoneCommand, type PhoneOutcome } from './phone.ts';

export interface Device {
  readonly id: string;
  readonly wakeOnly?: boolean;
  readonly kind: 'phone' | 'satellite';
  readonly owner: 'josh' | 'justin' | 'household';
}

const MAX_DEVICES = 64;
const MAX_SESSIONS = 256;
const MAX_PENDING_PER_PHONE = 64;
const ROUTE_TTL_MS = 60 * 60 * 1000;
const voiceSession = /^voice-android-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const secret = /^[0-9a-f]{64}$/;
const fields = {
  id: z.string().regex(/^[a-z][a-z0-9_-]{0,31}$/),
  token: z.string().regex(secret),
};
const entrySchema = z.discriminatedUnion('kind', [
  z.strictObject({ ...fields, kind: z.literal('phone'), wakeOnly: z.boolean().optional(), owner: z.enum(['josh', 'justin']) }),
  z.strictObject({ ...fields, kind: z.literal('satellite'), owner: z.literal('household') }),
]);

function digest(value: string): string {
  return createHash('sha256').update(value).digest('hex');
}

// PhoneBridge bounds command lifetime. Also bound concurrent commands, including
// those awaiting a result from a previous connection to this phone.
class DeviceBridge extends PhoneBridge {
  #inFlight = 0;

  private readonly timersOnly: boolean;

  constructor(logger: Logger, timersOnly: boolean) {
    super(logger);
    this.timersOnly = timersOnly;
  }

  override async dispatch(command: PhoneCommand): Promise<PhoneOutcome> {
    if (this.timersOnly && command.kind !== 'manage_timer') throw new Error('desktop timer only');
    if (this.#inFlight >= MAX_PENDING_PER_PHONE) throw new Error('phone busy');
    this.#inFlight++;
    try {
      return await super.dispatch(command);
    } finally {
      this.#inFlight--;
    }
  }
}

interface Binding {
  device: Device;
  route: string;
  wake: boolean;
  driving: boolean;
  conversationId: string;
  timeZone: string | undefined;
  turnIds: Set<string>;
  expiresAt: number;
  timer: NodeJS.Timeout;
}

export class DeviceRegistry {
  readonly #tokens = new Map<string, Device>();
  readonly #phones = new Map<string, { device: Device; bridge: PhoneBridge }>();
  readonly #sessions = new Map<string, Binding>();
  readonly #routes = new Map<string, string>();

  /** Accept parsed JSON. Never propagate validation details containing config values. */
  constructor(config: unknown, logger: Logger) {
    if (!Array.isArray(config) || config.length === 0 || config.length > MAX_DEVICES) {
      throw new Error('invalid device configuration');
    }
    const ids = new Set<string>();
    for (const entry of config) {
      const parsed = entrySchema.safeParse(entry);
      if (!parsed.success) throw new Error('invalid device configuration');
      const { id, kind, owner, token } = parsed.data;
      const key = digest(token);
      if (ids.has(id) || this.#tokens.has(key)) throw new Error('duplicate device configuration');
      ids.add(id);
      const wakeOnly = parsed.data.kind === 'phone' && parsed.data.wakeOnly;
      const device = Object.freeze({ id, kind, owner, ...(wakeOnly && { wakeOnly }) });
      this.#tokens.set(key, device);
      if (kind === 'phone') this.#phones.set(id, { device, bridge: new DeviceBridge(logger, Boolean(wakeOnly)) });
    }
  }

  authenticate(authorization: string | undefined): Device | undefined {
    if (typeof authorization !== 'string' || !authorization.startsWith('Bearer ')) return undefined;
    const token = authorization.slice('Bearer '.length);
    return secret.test(token) ? this.#tokens.get(digest(token)) : undefined;
  }

  bridge(id: string): PhoneBridge {
    const phone = this.#phones.get(id);
    if (!phone) throw new Error('unknown phone');
    return phone.bridge;
  }

  /** Only the immutable identity issued by this registry can authorize a binding. */
  bind(sessionId: string, device: Device, wake = false, driving = false, timeZone?: string): string {
    if (typeof sessionId !== 'string' || !voiceSession.test(sessionId) ||
        (device.wakeOnly && !wake) || this.#phones.get(device.id)?.device !== device) {
      throw new Error('invalid phone session');
    }
    const now = Date.now();
    // Reclaim idle entries before enforcing capacity, without evicting live calls.
    for (const [id, binding] of this.#sessions) {
      if (now >= binding.expiresAt) this.release(id);
    }
    if (this.#sessions.has(sessionId)) throw new Error('phone session already bound');
    if (this.#sessions.size >= MAX_SESSIONS) throw new Error('phone session limit reached');
    const route = randomBytes(32).toString('hex');
    const key = digest(route);
    if (this.#routes.has(key) || this.#tokens.has(key)) throw new Error('route collision');
    // Drop unused routes even while idle. Lookups also enforce the deadline
    // synchronously in case the event loop has not run the timer yet.
    const timer = setTimeout(() => { this.release(sessionId); }, ROUTE_TTL_MS);
    timer.unref();
    this.#sessions.set(sessionId, { device, route, wake, driving, timeZone,
      conversationId: randomBytes(16).toString('hex'), turnIds: new Set(), expiresAt: now + ROUTE_TTL_MS, timer });
    this.#routes.set(key, sessionId);
    return route;
  }

  forSession(sessionId: string): { device: Device; route: string } | undefined {
    const binding = this.#sessions.get(sessionId);
    if (!binding) return undefined;
    if (Date.now() >= binding.expiresAt) {
      this.release(sessionId);
      return undefined;
    }
    return { device: binding.device, route: binding.route };
  }

  // Reserve before any asynchronous dispatch. Never evict an earlier
  // reservation while the call is live, even on cancellation or timeout.
  claimTurn(sessionId: string, id: string): boolean {
    const binding = this.#sessions.get(sessionId);
    if (!binding || !this.forSession(sessionId) || binding.turnIds.size >= 1024 || binding.turnIds.has(id)) return false;
    binding.turnIds.add(id);
    return true;
  }

  call(sessionId: string) {
    const active = this.forSession(sessionId);
    const binding = this.#sessions.get(sessionId);
    if (!active || !binding) return undefined;
    return { ...active, conversationId: binding.conversationId, timeZone: binding.timeZone,
      wake: binding.wake, driving: binding.driving,
      limited: binding.wake || binding.device.owner !== 'josh' };
  }

  callForRoute(route: string) {
    if (!secret.test(route)) return undefined;
    const id = this.#routes.get(digest(route));
    return id === undefined ? undefined : this.call(id);
  }

  forRoute(route: string): Device | undefined {
    if (typeof route !== 'string' || !secret.test(route)) return undefined;
    const sessionId = this.#routes.get(digest(route));
    return sessionId === undefined ? undefined : this.forSession(sessionId)?.device;
  }

  release(sessionId: string): void {
    const binding = this.#sessions.get(sessionId);
    if (!binding) return;
    clearTimeout(binding.timer);
    this.#sessions.delete(sessionId);
    this.#routes.delete(digest(binding.route));
  }

  close(): void {
    this.#tokens.clear();
    for (const id of this.#sessions.keys()) this.release(id);
    const phones = [...this.#phones.values()];
    this.#phones.clear();
    for (const { bridge } of phones) bridge.close();
  }
}
