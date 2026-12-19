import type { IncomingMessage, ServerResponse } from 'node:http';

import type { Device } from './devices.ts';
import { history } from './voice-history.ts';

interface Offer {
  owner: string;
  source: string;
  won: boolean;
  until: number;
}

// Clip admission is separate from the right to open a conversation.
// An offer is issued once per fresh claim, including for a losing listener.
export class WakeClips {
  private readonly offers = new Map<string, Offer>();
  private active = 0;

  offer(device: Device, source: string, id: string, won: boolean): boolean {
    if (!process.env.MENTAT_HISTORY_SOCKET || device.owner === 'justin') return false;
    const now = performance.now();
    for (const [key, entry] of this.offers) {
      if (now >= entry.until) this.offers.delete(key);
    }
    if (this.offers.size >= 64) return false;
    this.offers.set(id, { owner: device.id, source, won, until: now + 15_000 });
    return true;
  }

  close(): void {
    this.offers.clear();
  }

  async upload(device: Device, req: IncomingMessage, res: ServerResponse): Promise<void> {
    const id = req.headers['x-mentat-wake'];
    const entry = typeof id === 'string' ? this.offers.get(id) : undefined;
    if (!entry || typeof id !== 'string' || entry.owner !== device.id ||
        performance.now() >= entry.until || !process.env.MENTAT_HISTORY_SOCKET) {
      res.writeHead(403).end();
      return;
    }
    this.offers.delete(id);
    const length = Number(req.headers['content-length']);
    if (!Number.isInteger(length) || length < 2 || length > 96_000 || length % 2 !== 0 ||
        req.headers['content-type'] !== 'application/octet-stream' || req.headers['content-encoding']) {
      res.writeHead(400).end();
      return;
    }
    if (this.active >= 8) {
      res.writeHead(503).end();
      return;
    }
    this.active++;
    const timeout = setTimeout(() => req.destroy(), 5000);
    const pcm = Buffer.alloc(length);
    try {
      let offset = 0;
      for await (const chunk of req) {
        if (!Buffer.isBuffer(chunk) || chunk.length > length - offset) break;
        offset += chunk.copy(pcm, offset);
      }
      if (!req.complete || offset !== length) {
        res.writeHead(400).end();
        return;
      }
      history({
        event: 'wake.clip', session: 'wake-' + id, claim: id, device: entry.source,
        outcome: entry.won ? 'won' : 'lost', pcm16le: pcm,
        metrics: { sample_rate_hz: 16_000, samples: length / 2, duration_ms: length / 32 },
      });
      res.writeHead(204).end();
    } catch {
      res.destroy();
    } finally {
      clearTimeout(timeout);
      pcm.fill(0);
      this.active--;
    }
  }
}
