import type { McpServerConfig } from '@anthropic-ai/claude-agent-sdk';
import type { FetchLike } from '@modelcontextprotocol/sdk/shared/transport.js';
import { z } from 'zod';

import type { Event, Turn } from './backend.ts';
import type { DeviceRegistry } from './devices.ts';
import { isReservedHouseSession } from './house-session.ts';
import { recallQuestion } from './turn-context.ts';
import { voiceClock, voiceFact } from './voice-facts.ts';
import { setPhoneTimer, timerSeconds } from './voice-timer.ts';

const HA = 'http://127.0.0.1:8123/api/';
const uncertain = "I couldn't confirm that with Home Assistant.";
const answer = z.union([
  z.strictObject({ status: z.literal('unhandled') }),
  z.strictObject({ status: z.literal('handled'), speech: z.string().trim().min(1).max(500) }),
]);

// Keep unrelated speech off the HA conversation bus. The actual decision on
// whether an intent and its targets are safe belongs to the Assist adapter.
function householdRequest(question: string): boolean {
  const words = question.trim().toLowerCase().replace(/[.?!]+$/, '')
    .replace(/^(?:(?:can|could|will|would) you )?(?:please )?/, '');
  if (/["“”\n\r;!?]|\b(?:and|or|then|if|when|unless|except|instead|don't|never|not|phone|timer|alarm|call|text|message|send|remind|email)\b/.test(words)) return false;
  if (/^(?:turn|switch|dim|brighten|adjust|increase|decrease|raise|lower|mute|unmute)\b/.test(words)) return true;
  // Named household playlists can have a default player. Assist checks the
  // complete phrase and authorizes the requested destination.
  if (/^play\b/.test(words) && /\boliv(?:e|ia)(?:['’]?s)?\b/.test(words) &&
    /\b(?:rain ?forest|jungle) (?:music|sounds|mix|playlist)\b/.test(words)) return true;
  if (/^play\b.*\bplaylist\b/.test(words)) return true;
  if (/^(?:play|pause|resume|stop|skip|next|previous)\b.+\b(?:in|on)\b/.test(words)) return true;
  return /^(?:set|change|make|is|are|what|which|how|tell me)\b/.test(words) &&
    /\b(?:lights?|lamps?|fans?|thermostats?|temperature|humidity|brightness|volume|music|speakers?|tv|heating|air conditioning)\b/.test(words);
}

async function homeIntent(
  question: string, conversationId: string, server: McpServerConfig | undefined,
  fetch: FetchLike, signal?: AbortSignal,
): Promise<string | undefined> {
  if (server?.type !== 'http' || server.url !== HA + 'mcp') return undefined;
  const token = process.env.HA_MCP_TOKEN;
  if (!token) return uncertain;
  const timeout = AbortSignal.timeout(3000);
  try {
    const response = await fetch(HA + 'mentat/phone_intent', {
      method: 'POST', redirect: 'error',
      headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
      body: JSON.stringify({ question, conversation_id: conversationId }),
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });
    if (response.status !== 200 || !response.body) {
      await response.body?.cancel();
      return uncertain;
    }
    const chunks: Uint8Array[] = [];
    let bytes = 0;
    const reader: ReadableStreamDefaultReader<Uint8Array> = response.body.getReader();
    for (;;) {
      const item = await reader.read();
      if (item.done) break;
      bytes += item.value.byteLength;
      if (bytes > 4096) {
        await reader.cancel();
        return uncertain;
      }
      chunks.push(item.value);
    }
    const result = answer.parse(JSON.parse(Buffer.concat(chunks).toString('utf8')));
    return result.status === 'handled' ? result.speech : undefined;
  } catch {
    signal?.throwIfAborted();
    return uncertain;
  }
}

interface VoiceRoute {
  reply?: string;
  clock?: string;
}

// Satellites have already given native timers and house commands to Assist.
// Only a registered phone needs that first pass here. Never execute a command
// parsed from free text, history, a mode transition or an assistant response.
export async function routeVoice(
  turn: Turn, devices: DeviceRegistry | undefined, ha: McpServerConfig | undefined,
  fetch: FetchLike, now = new Date(),
): Promise<VoiceRoute> {
  turn.signal?.throwIfAborted();
  const house = turn.meta?.surface === 'home-assistant' &&
    (turn.sessionId.startsWith('ha-') || isReservedHouseSession(turn.sessionId));
  const call = devices?.call(turn.sessionId);
  if (turn.voiceInput && (!call || turn.meta?.surface !== 'voice' || turn.meta.user !== call.device.owner ||
      turn.meta.voice_mode !== 'normal' || turn.meta.voice_language !== 'en')) throw new Error('Invalid voice call');
  if (!house && (!call || turn.meta?.voice_mode !== 'normal')) return {};
  const question = house ? recallQuestion(turn) : turn.voiceInput?.question;
  if (question) {
    const fact = voiceFact(question, now, call?.timeZone);
    if (fact) return { reply: fact };
    if (call && devices && turn.voiceInput) {
      const seconds = timerSeconds(question);
      if (seconds !== undefined) {
        return { reply: await setPhoneTimer(seconds, devices.bridge(call.device.id), turn.signal) };
      }
      if (householdRequest(question)) {
        // Resolve the first-person possessive only from the enrolled phone.
        const request = call.device.kind === 'phone' && /\bplaylist\b/i.test(question)
          ? question.replace(/^(\s*(?:(?:can|could|will|would) you )?(?:please )?play )my /i,
            "$1" + call.device.owner + "'s ")
          : question;
        const reply = await homeIntent(request, call.conversationId, ha, fetch, turn.signal);
        if (reply) return { reply };
      }
    }
  }
  // Leave non-temporal turns untouched. Relative questions need a fresh
  // reference even if a long-running session already has an older one.
  if (house && !/\b(?:time|date|days?|today|now|yesterday|tomorrow|tonight|morning|evening|midnight|noon|late|early|until|ago|week|month|year|hours?|minutes?|seconds?|when|clock)\b/i.test(question ?? '')) return {};
  return { clock: '[' + voiceClock(now, call?.timeZone) + ']' };
}

export function* localEvents(turn: Turn, text: string): Generator<Event> {
  turn.signal?.throwIfAborted();
  yield { kind: 'textDelta', text };
  yield { kind: 'done', result: {
    text, sessionId: turn.sessionId, isError: false, stopReason: 'end_turn', costUsd: 0,
    usage: { inputTokens: 0, outputTokens: 0, cacheReadInputTokens: 0, cacheCreationInputTokens: 0 },
  } };
}
