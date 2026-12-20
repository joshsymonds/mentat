// Include the satellite's pre-roll upload and second-stage verification.
// Only verified listeners participate. A refusal never occupies a slot.
const COLLECT_MS = 600;
const COOLDOWN_MS = 2_000;
const GRANT_MS = 5_000;
const MAX_PENDING = 64;
const MAX_IDS = 131_072;

type Kind = 'phone' | 'satellite';

interface Decision {
  id: string;
  won: boolean;
}

interface Candidate {
  id: string;
  kind: Kind;
  device: string;
  priority: number;
  quality: number;
  confidence: number;
}

interface Pending extends Candidate {
  signal: AbortSignal | undefined;
  finish(won: boolean): void;
}

const phoneFields = ['id', 'confidence', 'active', 'headset'];
const satelliteFields = [...phoneFields, 'satellite'];
const uuidV4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

function exactFields(body: unknown, fields: string[]): body is Record<string, unknown> {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) return false;
  const expected = Object.hasOwn(body, 'quality') ? fields.length + 1 : fields.length;
  return Reflect.ownKeys(body).length === expected && fields.every(key => Object.hasOwn(body, key));
}

// The caller authenticates the phone or HA group. Only HA can name an
// individual satellite, and its flags never count as phone activity.
function candidate(device: unknown, kind: unknown, body: unknown): Candidate | undefined {
  if (typeof device !== 'string' || !device || device.length > 256 ||
      device.trim() !== device || /\p{C}/u.test(device) ||
      (kind !== 'phone' && kind !== 'satellite') ||
      !exactFields(body, kind === 'phone' ? phoneFields : satelliteFields)) return undefined;

  const { id, confidence, active, headset } = body;
  const measured = Object.hasOwn(body, 'quality');
  const quality = measured ? body.quality : -1;
  if (typeof quality !== 'number' || !Number.isInteger(quality) ||
      (measured && (quality < 0 || quality > 100))) return undefined;
  if (typeof id !== 'string' || !uuidV4.test(id) ||
      typeof confidence !== 'number' || !Number.isFinite(confidence) ||
      confidence < 0 || confidence > 1 ||
      typeof active !== 'boolean' || typeof headset !== 'boolean') return undefined;

  if (kind === 'satellite') {
    const { satellite } = body;
    if (typeof satellite !== 'string' || satellite.length > 255 ||
        !/^assist_satellite\.[a-z0-9_]+$/.test(satellite)) return undefined;
    return { id, kind, device: satellite, priority: 1, quality, confidence };
  }
  return { id, kind, device, priority: headset ? 3 : active ? 2 : 0, quality, confidence };
}

function compare(a: Candidate, b: Candidate): number {
  // Only the PCM score is comparable across detectors. Presence and model
  // confidence break ties or provide compatibility for older installations.
  return b.quality - a.quality || b.priority - a.priority || b.confidence - a.confidence ||
    (a.device < b.device ? -1 : a.device > b.device ? 1 : 0);
}

/** One arbiter per daemon. A win selects a listener and conveys no authority. */
export class WakeArbiter {
  private readonly seen = new Set<string>();
  private readonly pending = new Map<string, Pending>();
  private readonly grants = new Map<string, { device: string; expires: number }>();
  private timer?: NodeJS.Timeout;
  private deadline = 0;
  private cooldownUntil = 0;
  private closed = false;

  claim(device: string, kind: Kind, body: unknown, signal?: AbortSignal,
    onFresh?: (source: string) => void, verify?: () => Promise<boolean>): Promise<Decision> {
    const entry = candidate(device, kind, body);
    if (!entry) return Promise.reject(new TypeError('Invalid wake claim'));
    const { id } = entry;
    const lost = { id, won: false };
    if (this.closed || this.seen.has(id)) return Promise.resolve(lost);

    // UUIDv4 has no timestamp. Remember even losers and late arrivals for
    // this arbiter's lifetime. Fail closed instead of evicting replay guards.
    if (this.seen.size >= MAX_IDS) return Promise.reject(new RangeError('Wake claim capacity exhausted'));
    this.seen.add(id);
    onFresh?.(entry.device);
    // Reserve the UUID before the asynchronous check to prevent duplicate
    // work. Do not start a collection window or cooldown until it passes.
    if (verify) {
      const arrived = performance.now();
      return verify().then(ok => ok && arrived >= this.cooldownUntil
        ? this.collect(entry, signal) : lost);
    }
    return this.collect(entry, signal);
  }

  private collect(entry: Candidate, signal?: AbortSignal): Promise<Decision> {
    const { id, kind } = entry;
    const lost = { id, won: false };
    if (this.closed) return Promise.resolve(lost);

    const now = performance.now();
    // An incoming request can run before an overdue timer in the event loop.
    if (this.timer && now >= this.deadline) this.decide(now);
    const key = `${kind}:${entry.device}`;
    if (signal?.aborted || now < this.cooldownUntil ||
        this.pending.size >= MAX_PENDING || this.pending.has(key)) return Promise.resolve(lost);

    return new Promise(resolve => {
      const abort = () => {
        this.pending.delete(key);
        if (this.pending.size === 0) this.stopTimer();
        finish(false);
      };
      const finish = (won: boolean) => {
        signal?.removeEventListener('abort', abort);
        resolve({ id, won });
      };
      this.pending.set(key, { ...entry, signal, finish });
      signal?.addEventListener('abort', abort, { once: true });
      if (!this.timer) {
        this.deadline = now + COLLECT_MS;
        this.schedule(COLLECT_MS);
      }
    });
  }

  /** Check and burn synchronously, before starting any asynchronous token work. */
  consume(device: string, id: string): boolean {
    const grant = this.grants.get(id);
    if (grant?.device !== device) return false;
    this.grants.delete(id);
    return performance.now() < grant.expires;
  }

  close(): void {
    this.closed = true;
    this.stopTimer();
    for (const entry of this.pending.values()) entry.finish(false);
    this.pending.clear();
    this.grants.clear();
    this.seen.clear();
  }

  private schedule(delay: number): void {
    this.timer = setTimeout(() => {
      const now = performance.now();
      // Node timers can fire a fraction of a millisecond early.
      if (now < this.deadline) this.schedule(Math.ceil(this.deadline - now));
      else this.decide(now);
    }, delay);
    this.timer.unref();
  }

  private stopTimer(): void {
    clearTimeout(this.timer);
    delete this.timer;
  }

  private decide(now: number): void {
    this.stopTimer();
    // Another abort listener may be running before our withdrawal callback.
    const winner = [...this.pending.values()].filter(entry => !entry.signal?.aborted).sort(compare)[0];
    if (winner) this.cooldownUntil = now + COOLDOWN_MS;
    // At most three live grants can overlap. Expire lazily, without timers.
    for (const [id, grant] of this.grants) {
      if (now >= grant.expires) this.grants.delete(id);
    }
    if (winner?.kind === 'phone') {
      this.grants.set(winner.id, { device: winner.device, expires: now + GRANT_MS });
    }
    for (const entry of this.pending.values()) entry.finish(entry === winner);
    this.pending.clear();
  }
}
