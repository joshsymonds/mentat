import { z } from 'zod';
import type { Turn } from './backend.ts';

// Reserve malformed suffixes too. Namespace membership never grants admission.
export function isReservedHouseSession(sessionId: string): boolean {
  return sessionId.startsWith('voice-house-v1-');
}

export interface HouseAdmission {
  readonly version: 'house-v1';
  readonly interactionId: string;
  readonly room: `house-v1-${string}`;
  readonly participant: `adapter-${string}`;
  readonly sessionId: `voice-house-v1-${string}`;
  readonly satellite: string;
  readonly device: string;
  readonly area: string;
  readonly surface: 'home-assistant';
  readonly approval: 'household';
}

export interface HouseDispatch {
  readonly admission: HouseAdmission;
  readonly text: string;
}

// Only server code calls this capability. It is absent from Backend and JSON.
export const houseDispatch = Symbol('houseDispatch');
export const housePrestart = Symbol('housePrestart');

const attribute = z.string().min(1).refine(value =>
  value.trim() === value && !/[\p{C}\p{Z}]/u.test(value.replaceAll(' ', '')),
);

const dispatchSchema = z.strictObject({
  admission: z.strictObject({
    version: z.literal('house-v1'),
    interactionId: z.string().regex(/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/)
      .refine(id => id !== '00000000-0000-0000-0000-000000000000'),
    room: z.string(),
    participant: z.string(),
    sessionId: z.string(),
    satellite: attribute,
    device: attribute,
    area: attribute,
    surface: z.literal('home-assistant'),
    approval: z.literal('household'),
  }),
  text: z.string().refine(value => value.trim() !== ''),
});

/** Validate and snapshot the trusted projection before any asynchronous work. */
export function houseTurn(request: HouseDispatch, signal?: AbortSignal): Turn {
  const { admission, text } = dispatchSchema.parse(request);
  const { interactionId, satellite, device, area, surface } = admission;
  const room = `house-v1-${interactionId}`;
  const sessionId = `voice-${room}`;
  if (admission.room !== room || admission.participant !== `adapter-${interactionId}` ||
      admission.sessionId !== sessionId) {
    throw new Error('mismatched household identity');
  }
  signal?.throwIfAborted();
  return {
    sessionId,
    text,
    meta: Object.freeze({ surface, satellite, device, area }),
    ...(signal !== undefined && { signal }),
  };
}

export function selectsHouseSession(record: object): boolean {
  return ['session_id', 'sessionId'].some(key => {
    const value: unknown = Reflect.get(record, key);
    return typeof value === 'string' && isReservedHouseSession(value);
  });
}
