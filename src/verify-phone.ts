import { createConnection } from 'node:net';

import type { Device } from './devices.ts';
import { history } from './voice-history.ts';
import type { WakeArbiter } from './wake.ts';

type Verdict = 'accepted' | 'rejected' | 'unavailable';
const TAIL_BYTES = 3200; // 100 ms of real audio after the phone detector fired.
const MAX_BYTES = 96000 + TAIL_BYTES;
const TIMEOUT_MS = 1350;

/** One request per local connection. Only a single ASCII 1 followed by EOF accepts. */
export function checkWake(path: string, pcm: Buffer, signal: AbortSignal): Promise<Verdict> {
  if (!path || signal.aborted) return Promise.resolve('unavailable');
  return new Promise<Verdict>(resolve => {
    const socket = createConnection({ path });
    const cancel = () => { finish('unavailable'); };
    const timer = setTimeout(cancel, TIMEOUT_MS);
    function finish(verdict: Verdict): void {
      clearTimeout(timer);
      signal.removeEventListener('abort', cancel);
      socket.destroy();
      resolve(verdict);
    }
    signal.addEventListener('abort', cancel, { once: true });
    let answer: number | undefined;
    socket.on('error', cancel);
    socket.once('close', cancel);
    socket.once('connect', () => {
      const header = Buffer.alloc(4);
      header.writeUInt32BE(pcm.length);
      socket.write(header);
      socket.write(pcm);
    });
    socket.on('data', (chunk: Buffer) => {
      if (answer !== undefined || chunk.length !== 1) cancel();
      else answer = chunk[0];
    });
    socket.once('end', () => {
      finish(answer === 49 ? 'accepted' : answer === 48 ? 'rejected' : 'unavailable');
    });
  }).catch(() => 'unavailable' as const);
}

export class PhoneVerification {
  private readonly busy = new Set<string>();
  private readonly shutdown = new AbortController();
  private readonly path: string;

  constructor(path: string) {
    this.path = path;
  }

  close(): void {
    this.shutdown.abort();
  }

  async claim(arbiter: WakeArbiter, device: Device, input: unknown, signal: AbortSignal) {
    if (device.kind !== 'phone' || !input || typeof input !== 'object' || !('pcm16le' in input)) {
      throw new TypeError('Missing wake audio');
    }
    const { pcm16le, ...metadata } = input;
    if (typeof pcm16le !== 'string' || pcm16le.length > 4 * Math.ceil(MAX_BYTES / 3)) {
      throw new TypeError('Invalid wake audio');
    }
    const pcm = Buffer.from(pcm16le, 'base64');
    try {
      if (pcm.length <= TAIL_BYTES || pcm.length > MAX_BYTES || pcm.length % 2 ||
          pcm.toString('base64') !== pcm16le) throw new TypeError('Invalid PCM');
      const abort = AbortSignal.any([signal, this.shutdown.signal]);
      let source: string | undefined;
      let verdict: Verdict = 'unavailable';
      let elapsed = 0;
      const result = await arbiter.claim(device.id, 'phone', metadata, abort,
        name => { source = name; }, async () => {
          if (this.busy.has(device.id) || this.busy.size >= 4) return false;
          const start = performance.now();
          this.busy.add(device.id);
          try {
            verdict = await checkWake(this.path, pcm, abort);
            return verdict === 'accepted';
          } finally {
            this.busy.delete(device.id);
            elapsed = Math.round(performance.now() - start);
          }
        });
      if (source && device.owner === 'josh' && process.env.MENTAT_HISTORY_SOCKET) {
        const fields = { session: 'wake-' + result.id, claim: result.id, device: source };
        const outcome = result.won ? 'won' : 'lost';
        history({ ...fields, event: 'wake.verification', outcome: verdict, ms: elapsed });
        const metrics: Record<string, number | boolean> = {};
        for (const [name, value] of Object.entries(metadata)) {
          if (typeof value === 'number' || typeof value === 'boolean') metrics[name] = value;
        }
        history({ ...fields, event: 'wake.result', outcome, metrics });
        const clip = pcm.subarray(0, pcm.length - TAIL_BYTES);
        history({ ...fields, event: 'wake.clip', outcome, pcm16le: clip,
          metrics: { sample_rate_hz: 16_000, samples: clip.length / 2, duration_ms: clip.length / 32 } });
      }
      return result;
    } finally {
      pcm.fill(0);
    }
  }
}
