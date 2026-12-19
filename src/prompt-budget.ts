// Limits apply to the exact UTF-8 text Mentat sends, including separators.
// Never truncate operator instructions, the user's request or a quoted fact.
export const SYSTEM_BYTES = 32 * 1024;
export const MESSAGE_BYTES = 32 * 1024;
export const RECALL_BYTES = 1024;
export const SESSION_RECALL_BYTES = 4096;
export const TRANSCRIPT_BYTES = 12 * 1024;

export function appendIfFits(text: string, section: string, budget: number): string {
  const combined = text ? `${text}\n\n${section}` : section;
  return Buffer.byteLength(combined) <= budget ? combined : text;
}
