import { addAbortListener } from 'node:events';

import type { PhoneBridge } from './phone.ts';

const day = 24 * 60 * 60;
const small = [
  'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten',
  'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen',
  'eighteen', 'nineteen',
];
const tens = ['twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety'];
const numbers = new Map<string, number>();
small.forEach((word, i) => numbers.set(word, i + 1));
tens.forEach((word, i) => {
  const base = (i + 2) * 10;
  numbers.set(word, base);
  for (const [j, digit] of small.slice(0, 9).entries()) {
    numbers.set(word + ' ' + digit, base + j + 1);
    numbers.set(word + '-' + digit, base + j + 1);
  }
});

function cardinal(text: string): number | undefined {
  if (/^[1-9]\d{0,4}$/u.test(text)) return Number(text);
  const hundreds = /^(\w+) hundred(?: (?:and )?(.+))?$/u.exec(text);
  if (!hundreds?.[1]) return numbers.get(text);
  const n = numbers.get(hundreds[1]);
  const rest = hundreds[2] ? numbers.get(hundreds[2]) : 0;
  if (n && n < 10 && rest !== undefined) return 100 * n + rest;
}

// Only split a hyphen inside a known number or between a quantity and its
// unit. Stripping punctuation up front could turn a negative into a command.
const part = /^(.+?)(?:[ -]|(?<=\d))(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?=$|[ ,])/u;

function amount(quantity: string, unit: string, trailingHalf: boolean): number | undefined {
  const article = unit.startsWith('h') ? 'an' : 'a';
  if (quantity === article) {
    if (!unit.endsWith('s')) return trailingHalf ? 1.5 : 1;
    return;
  }
  if (quantity === 'half' || quantity === 'a half' || quantity === 'half ' + article) {
    if (!trailingHalf && !unit.endsWith('s')) return 0.5;
    return;
  }
  const mixed = /^(.+)(?: and a half|-and-a-half)$/u.exec(quantity);
  if (mixed && trailingHalf) return;
  const n = cardinal(mixed?.[1] ?? quantity);
  if (n !== undefined) return mixed || trailingHalf ? n + 0.5 : n;
}

function duration(text: string): number | undefined {
  let total = 0;
  let previous = Infinity;
  while (text) {
    const match = part.exec(text);
    if (!match?.[1] || !match[2]) return;
    const unit = match[2];
    const scale = unit.startsWith('h') ? 3600 : unit.startsWith('m') ? 60 : 1;
    // Strictly descending units bound this loop to three components.
    if (scale >= previous) return;

    text = text.slice(match[0].length);
    const trailingHalf = text === ' and a half';
    const count = amount(match[1], unit, trailingHalf);
    if (count === undefined) return;
    const seconds = count * scale;
    if (!Number.isInteger(seconds) || seconds >= previous) return;
    total += seconds;
    previous = scale;
    if (!text || trailingHalf) break;
    const join = /^(?:, ?| )(?:and )?(?=\w)/u.exec(text);
    if (!join) return;
    text = text.slice(join[0].length);
  }
  if (total > 0 && total <= day) return total;
}

/** Recognize one complete timer request. Leave everything else to the caller. */
export function timerSeconds(question: string): number | undefined {
  if (question.length > 200) return;
  const text = question.trim().toLowerCase()
    .replace(/\s+/gu, ' ')
    .replace(/[‐‑]/gu, '-')
    .replace(/ ?[.!?]$/u, '')
    .replace(/^(?:hey )?mentat,? /u, '')
    .replace(/^(?:please,? )?(?:can|could|will|would) you /u, '')
    .replace(/^please,? /u, '')
    .replace(/,? please$/u, '')
    .replace(/ (?:for me|on my phone)$/u, '');
  const command = /^(?:set|start) (?:me )?(.+)$/u.exec(text)?.[1];
  if (!command) return;
  const after = /^(?:a )?timer for (.+)$/u.exec(command)?.[1];
  if (after) return duration(after);
  const before = /^(.+) timer$/u.exec(command)?.[1];
  if (!before) return;
  // In "a minute timer" the article itself supplies the quantity.
  return duration(before.replace(/^(?:a|an) (?!(?:a|an|hour|hr|minute|min|second|sec)\b)/u, ''));
}

function spokenDuration(seconds: number): string {
  const parts: string[] = [];
  for (const [unit, scale] of [['hour', 3600], ['minute', 60], ['second', 1]] as const) {
    const value = Math.floor(seconds / scale);
    if (value) parts.push(String(value) + ' ' + unit + (value === 1 ? '' : 's'));
    seconds %= scale;
  }
  return new Intl.ListFormat('en', { type: 'conjunction' }).format(parts);
}

const unconfirmed = "I couldn't confirm whether the timer started. Check your phone.";

function failure(error: unknown): string {
  if (!(error instanceof Error)) return unconfirmed;
  switch (error.message) {
    case 'device locked': return "Your phone is locked. I couldn't start the timer.";
    case 'phone offline': return "Your phone is offline. I couldn't confirm the timer.";
    case 'phone busy': return "Your phone is busy. I couldn't send the timer request.";
    case 'expired': return 'The timer request expired before it could start.';
    case 'overlay permission missing': return 'I need permission to display over other apps to start a timer.';
    case 'no handler': return "Your phone couldn't find an app to start the timer.";
    default: return unconfirmed;
  }
}

export async function setPhoneTimer(
  seconds: number,
  bridge: Pick<PhoneBridge, 'dispatch'>,
  signal?: AbortSignal,
): Promise<string> {
  signal?.throwIfAborted();
  if (!Number.isInteger(seconds) || seconds < 1 || seconds > day) {
    throw new RangeError('Expected a timer of 1 to 86400 whole seconds');
  }

  // A dispatched intent cannot be recalled. Stop waiting on cancellation,
  // leaving the bridge to settle its own command (including a late error).
  let listener: Disposable | undefined;
  const cancelled = new Promise<undefined>(resolve => {
    if (signal) listener = addAbortListener(signal, () => { resolve(undefined); });
  });
  try {
    const pending = bridge.dispatch({ kind: 'timer', seconds });
    const result = await Promise.race([pending, cancelled]);
    signal?.throwIfAborted();
    // Android reports launching ACTION_SET_TIMER, never countdown state.
    return result?.detail === 'launched'
      ? `I asked your phone to start a timer for ${spokenDuration(seconds)}.`
      : unconfirmed;
  } catch (error) {
    signal?.throwIfAborted();
    return failure(error);
  } finally {
    listener?.[Symbol.dispose]();
  }
}
