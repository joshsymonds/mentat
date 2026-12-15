import { isDeepStrictEqual } from 'node:util';
import { z } from 'zod';
import type { Event } from './backend.ts';
import { houseTurn, type HouseAdmission, type HouseDispatch } from './house-session.ts';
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
