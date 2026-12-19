import { z } from 'zod';

import type { Turn } from './backend.ts';
import { isReservedHouseSession } from './house-session.ts';

// The duplex worker serializes the current request separately from interrupted audio.
const houseEnvelope = z.strictObject({ previous: z.unknown(), request: z.string().max(500) });

// The phone worker sends a persona, instructions and recent history before
// the current question. None of that surrounding text is a search query.
export function recallQuestion(turn: Turn): string | undefined {
  const { sessionId, meta, text } = turn;
  if (isReservedHouseSession(sessionId) && meta?.surface === 'home-assistant' &&
      text.includes('\nAnswer only the current request. ')) {
    try {
      const envelope = houseEnvelope.parse(JSON.parse(text.slice(text.lastIndexOf('\n') + 1)));
      const question = envelope.request.trim();
      return question && !/[\p{Cc}\p{Zl}\p{Zp}]/u.test(envelope.request) ? question : undefined;
    } catch {
      return undefined;
    }
  }
  if ((sessionId.startsWith('ha-') && meta?.surface === 'home-assistant') ||
      (sessionId.startsWith('chat-') && meta?.surface === 'chat')) {
    const question = text.trim();
    return question && question.length <= 500 && !/[\r\n]/.test(question) ? question : undefined;
  }
  if (!sessionId.startsWith('voice-android-') || meta?.surface !== 'voice' ||
      (meta.user !== 'josh' && meta.user !== 'justin') || meta.voice_mode !== 'normal') return undefined;
  if (turn.voiceInput) return turn.voiceInput.question;
  const parts = text.split('\n\nQuestion:\n');
  if (parts.length !== 2) return undefined;
  const question = parts[1]?.trim();
  // The worker can append a multi-line voice mode transition. Skip any
  // uncertain boundary, including embedded prompt markers from old turns.
  if (!question || question.length > 500 || /[\r\n]/.test(question)) return undefined;
  return question;
}

const roomSchema = z.strictObject({
  lights_on: z.int().min(0).max(64).optional(),
  lights_known: z.int().min(1).max(64).optional(),
  media_playing: z.boolean().optional(),
});

// The adapter verifies device membership and exposure. Validate again here
// and render only fixed phrases and counts. This never authorizes a tool.
export function roomObservation({ sessionId, meta }: Turn): string | undefined {
  if (!sessionId.startsWith('ha-') || meta?.surface !== 'home-assistant' ||
      !meta.area?.trim() || !meta.device_id?.trim() ||
      !/^assist_satellite\.[a-z0-9_]+$/.test(meta.satellite_id ?? '') ||
      !meta.room_state || meta.room_state.length > 128) return undefined;
  try {
    const parsed = roomSchema.safeParse(JSON.parse(meta.room_state));
    if (!parsed.success) return undefined;
    const { lights_on: on, lights_known: known, media_playing: playing } = parsed.data;
    const facts: string[] = [];
    if (on !== undefined || known !== undefined) {
      if (on === undefined || known === undefined || on > known) return undefined;
      facts.push(`Lights on among recent reports: ${String(on)} of ${String(known)}.`);
    }
    if (playing !== undefined) facts.push(playing ? 'Playback reported.' : 'No playback reported.');
    if (facts.length === 0) return undefined;
    return `[Room snapshot for this turn only. ${facts.join(' ')} Verify before acting.]`;
  } catch {
    return undefined;
  }
}
