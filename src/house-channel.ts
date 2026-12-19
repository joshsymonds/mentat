import type { Duplex } from 'node:stream';
import { isDeepStrictEqual } from 'node:util';
import { z } from 'zod';
import type { Event } from './backend.ts';
import type { ClaudeCode } from './claudecode.ts';
import { housePrestart, houseTurn, type HouseAdmission, type HouseDispatch } from './house-session.ts';
import { dispatchHousehold, type SessionTracker } from './server.ts';
import { errorLine, toWireLine } from './wire.ts';

const responseId = z.string().regex(/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/)
  .refine(id => id !== '00000000-0000-0000-0000-000000000000');
const interactionId = z.string();
const control = z.discriminatedUnion('kind', [
  z.strictObject({ kind: z.literal('dispatch'), interactionId, responseId,
    request: z.strictObject({ admission: z.record(z.string(), z.string()), text: z.string() }) }),
  z.strictObject({ kind: z.literal('cancel'), interactionId, responseId }),
  z.strictObject({ kind: z.literal('teardown'), interactionId }),
]);

type Control =
  | { kind: 'dispatch'; interactionId: string; responseId: string; request: HouseDispatch }
  | { kind: 'cancel'; interactionId: string; responseId: string }
  | { kind: 'teardown'; interactionId: string };

// One codec per private stream. The owner tracks outstanding IDs and stream lifetime.
export class HouseChannel {
  private readonly admission: HouseAdmission;

  constructor(trusted: HouseAdmission) {
    houseTurn({ admission: trusted, text: 'validate' });
    this.admission = Object.freeze({ ...trusted });
  }

  decode(line: string): Control {
    const raw: unknown = JSON.parse(line);
    if (JSON.stringify(raw) + '\n' !== line) throw new Error('invalid household framing');
    const message = control.parse(raw);
    if (!isDeepStrictEqual(raw, message)) throw new Error('unexpected household fields');
    if (message.interactionId !== this.admission.interactionId) throw new Error('foreign interaction');
    if (message.kind !== 'dispatch') return message;
    if (!isDeepStrictEqual(message.request.admission, this.admission) ||
        /\p{Cs}/u.test(message.request.text)) throw new Error('invalid household request');
    const request = { admission: this.admission, text: message.request.text };
    houseTurn(request);
    return { ...message, request };
  }

  encode(id: string, event: Event | 'error'): string | null {
    const header = { kind: 'event', interactionId: this.admission.interactionId,
      responseId: responseId.parse(id) };
    const wire = event === 'error' ? errorLine('household turn failed') : toWireLine(event);
    if (wire === null) return null;
    return JSON.stringify({ ...header, event: JSON.parse(wire) as unknown }) + '\n';
  }
}

// The caller supplies one already-admitted connection. Keep reading controls
// while the backend is starting, streaming or draining a cancelled response.
export async function serveHouseChannel(
  trusted: HouseAdmission,
  backend: ClaudeCode,
  tracker: SessionTracker,
  stream: Duplex,
): Promise<void> {
  const codec = new HouseChannel(trusted);
  const sessionId = trusted.sessionId;
  // A failed warmup may fall back to the normal first dispatch. closeSession
  // waits for pending creation even if this stream ends before a request.
  void backend[housePrestart](trusted).catch(() => undefined);
  const consumed = new Set<string>();
  const pending = new Set<Promise<void>>();
  // Generation can finish seconds before playback stops. Keep the last
  // allocation addressable after done, independently of the in-flight task.
  let latest: string | undefined;
  let reset = false;
  let active: { id: string; controller: AbortController } | undefined;

  function deliver(id: string, event: Event | 'error'): void {
    if (active?.id !== id || stream.destroyed) return;
    const line = codec.encode(id, event);
    if (line === null) return;
    if (event === 'error' || event.kind === 'done') active = undefined;
    // A failed write is uncertain. Never try a second write on this stream.
    try {
      stream.write(line);
    } catch {
      stream.destroy();
    }
  }

  async function dispatch(id: string, request: HouseDispatch, signal: AbortSignal): Promise<void> {
    tracker.beginTurn(sessionId);
    try {
      if (reset) {
        reset = false;
        // Snapshot earlier dispatches before this one joins pending. Drain
        // cancelled tools, then drop the private child and its unseen text.
        await Promise.all(pending);
        await backend.closeSession(sessionId);
      }
      for await (const event of await dispatchHousehold(backend, request, signal, id)) {
        if (signal.aborted || stream.destroyed) break;
        if (event.kind === 'done' && event.result.isError) {
          deliver(id, 'error');
        } else if (event.kind === 'toolResult' && event.isError) {
          deliver(id, { ...event, content: '' });
        } else {
          deliver(id, event);
        }
      }
    } catch {
      deliver(id, 'error');
    } finally {
      tracker.endTurn(sessionId);
    }
  }

  function accept(message: Control): void {
    if (message.kind === 'teardown') {
      stream.destroy();
      return;
    }
    const id = message.responseId;
    if (message.kind === 'cancel') {
      if (latest === id) reset = true;
      if (active?.id === id) {
        const { controller } = active;
        active = undefined;
        controller.abort();
      }
      return;
    }
    if (consumed.has(id)) return;
    consumed.add(id);
    if (active !== undefined) throw new Error('overlapping household responses');
    const controller = new AbortController();
    latest = id;
    active = { id, controller };
    const task = dispatch(id, message.request, controller.signal).catch(() => {
      stream.destroy();
    });
    pending.add(task);
    void task.then(() => pending.delete(task));
  }

  try {
    const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
    let partial = '';
    for await (const chunk of stream as AsyncIterable<Buffer>) {
      const lines = (partial + decoder.decode(chunk, { stream: true })).split('\n');
      partial = lines.pop() ?? '';
      for (const line of lines) {
        if (stream.destroyed) return;
        accept(codec.decode(line + '\n'));
      }
    }
  } catch {
    // Invalid framing, foreign admission and transport failures all end the
    // connection. Neither input nor error text is safe to echo or log.
  } finally {
    active?.controller.abort();
    stream.destroy();
    await Promise.all(pending);
    await backend.closeSession(sessionId);
  }
}
