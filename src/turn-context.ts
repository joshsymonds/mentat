import type { Turn } from './backend.ts';

// The phone worker sends a persona, instructions and recent history before
// the current question. None of that surrounding text is a search query.
export function recallQuestion(turn: Turn): string | undefined {
  const { sessionId, meta, text } = turn;
  if (!sessionId.startsWith('voice-android-') || meta?.surface !== 'voice' ||
      meta.user !== 'josh' || meta.voice_mode !== 'normal') return undefined;
  const parts = text.split('\n\nQuestion:\n');
  if (parts.length !== 2) return undefined;
  const question = parts[1]?.trim();
  // The worker can append a multi-line voice mode transition. Skip any
  // uncertain boundary, including embedded prompt markers from old turns.
  if (!question || question.length > 500 || /[\r\n]/.test(question)) return undefined;
  return question;
}
