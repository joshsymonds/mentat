import type { Turn } from './backend.ts';
import type { DeviceRegistry } from './devices.ts';
import { isReservedHouseSession } from './house-session.ts';
import { voiceClock } from './voice-facts.ts';

// Validate enrollment and supply trusted context. Only the model interprets speech.
export function voiceContext(turn: Turn, devices?: DeviceRegistry, now = new Date()): string | undefined {
  turn.signal?.throwIfAborted();
  const house = turn.meta?.surface === 'home-assistant' &&
    (turn.sessionId.startsWith('ha-') || isReservedHouseSession(turn.sessionId));
  const call = devices?.call(turn.sessionId);
  if (turn.voiceInput && (!call || turn.meta?.surface !== 'voice' || turn.meta.user !== call.device.owner ||
      turn.meta.voice_mode !== 'normal' || turn.meta.voice_language !== 'en')) throw new Error('Invalid voice call');
  if (!house && call?.device === undefined) return undefined;
  if (!house && turn.meta?.voice_mode !== 'normal') return undefined;
  return '[' + voiceClock(now, call?.timeZone) + ']';
}
