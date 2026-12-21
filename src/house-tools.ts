import { createSdkMcpServer, tool } from '@anthropic-ai/claude-agent-sdk';
import type { FetchLike } from '@modelcontextprotocol/sdk/shared/transport.js';
import { z } from 'zod';

import type { DeviceRegistry } from './devices.ts';
import type { TurnContext } from './policy.ts';

export const HA_API = 'http://127.0.0.1:8123/api/';
export const HOUSE_GUIDANCE = [
  'Interpret the current request in context. Do not act on old requests, overheard dialogue or quoted commands.',
  'Use the house tools for entertainment, managed timers, openings and garage requests. Never replay an uncertain action.',
  'Use entertainment for the living room TV, volume and playlists. Selecting Steam Machine does not boot it.',
  `Olive's jungle sounds use the exact playlist name "Olive's Rainforest Music" with no owner. Default to whole house. Ask about ambiguous players or owners.`,
  'For a timer use manage_timer on this device. List first when a reference is unclear. Ask if multiple timers match.',
  'Check house_openings before reporting closure. Mention unavailable or unreliable contacts. Closed does not establish locked.',
  'Garage movement requires separate approval on the phone. Waiting for approval is not movement. Never operate the cover directly.',
].join(' ');

const label = z.string().trim().min(1).max(64).regex(/^[^\p{C}]+$/u);
const seconds = z.number().int().min(1).max(86400);
const timer = {
  operation: z.enum(['start', 'list', 'update', 'cancel']),
  seconds: seconds.optional(),
  deltaSeconds: z.number().int().min(-86400).max(86400).optional(),
  label: label.optional(),
  id: label.optional(),
};
const media = {
  action: z.enum(['tv', 'volume', 'playlist', 'status']),
  source: z.enum(['Apple TV', 'Steam Machine', 'Off']).optional(),
  audio: z.enum(['TV', 'music']).optional(),
  direction: z.enum(['up', 'down']).optional(),
  room_only: z.boolean().optional(),
  name: z.string().trim().min(1).max(160).optional(),
  owner: z.enum(['josh', 'justin']).optional(),
  target: z.enum(['living room', 'whole house']).optional(),
};
const entertainment = z.discriminatedUnion('action', [
  z.strictObject({ action: z.literal('tv'), source: media.source.unwrap() }),
  z.strictObject({ action: z.literal('status') }),
  z.strictObject({ action: z.literal('volume'), audio: media.audio.unwrap(),
    direction: media.direction.unwrap(), room_only: z.boolean() }),
  z.strictObject({ action: z.literal('playlist'), name: media.name.unwrap(),
    owner: media.owner, target: media.target.unwrap() }),
]);

interface Active {
  current: TurnContext | null;
  signal?: AbortSignal | undefined;
  revoked?: boolean;
}
function text(value: unknown, isError = false) {
  return { isError, content: [{ type: 'text' as const, text: JSON.stringify(value) }] };
}

async function post(fetch: FetchLike, path: string, input: object, signal?: AbortSignal) {
  const token = process.env.HA_MCP_TOKEN;
  if (!token) throw Error('Unavailable');
  const deadline = AbortSignal.timeout(path === 'mentat/entertainment' ? 45000 : 6000);
  const response = await fetch(HA_API + path, {
    method: 'POST', redirect: 'error', body: JSON.stringify(input),
    headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
    signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
  });
  if (response.status !== 200 || !response.body) {
    await response.body?.cancel();
    throw Error('Unavailable');
  }
  const data: Uint8Array[] = [];
  let size = 0;
  const reader: ReadableStreamDefaultReader<Uint8Array> = response.body.getReader();
  for (;;) {
    const part = await reader.read();
    if (part.done) break;
    size += part.value.length;
    if (size > 32768) {
      await reader.cancel();
      throw Error('Oversize response');
    }
    data.push(part.value);
  }
  const body: unknown = JSON.parse(Buffer.concat(data).toString('utf8'));
  if (path.startsWith('services/script/')) {
    return text(z.object({ service_response: z.record(z.string(), z.unknown()) }).parse(body).service_response);
  }
  const result = z.object({ ok: z.boolean(), detail: z.string().max(24576) }).parse(body);
  return text(result.detail, !result.ok);
}

const timerFailure = z.object({
  error: z.enum(['expired', 'timer limit reached', 'too many timer requests', 'not found',
    'ambiguous', 'duration out of range', 'exact alarm permission required', 'alarm volume is muted']),
  timers: z.array(z.object({ id: label, label: label.optional(),
    remainingSeconds: z.number().int().min(0).max(86400) })).max(16),
});

function deviceTimerFailure(error: unknown) {
  if (!(error instanceof Error)) throw error;
  if (['device locked', 'timer not uniquely identified', 'invalid total duration'].includes(error.message)) {
    return text(error.message, true);
  }
  // Only surface a known rejection, never raw transport errors.
  return text(timerFailure.parse(JSON.parse(error.message)), true);
}

// A prepared session has no authority. Resolve identity for each call from
// the active turn and never accept a device, room ID, URL or service from speech.
export function houseTools(context: Active, devices: DeviceRegistry | undefined, fetch: FetchLike, localHA = true) {
  const writes = new WeakMap<TurnContext, Set<string>>();
  type Call = NonNullable<ReturnType<DeviceRegistry['call']>>;
  const inactive = () => context.revoked === true || context.signal?.aborted === true;
  async function invoke(writeKey: string | undefined,
    run: (turn: TurnContext, call?: Call) => Promise<ReturnType<typeof text>>) {
    const turn = context.current;
    if (!turn || inactive()) return text('Inactive turn', true);
    const call = devices?.call(turn.sessionId);
    if (turn.meta.surface !== 'home-assistant' && !(turn.meta.surface === 'voice' && call &&
        turn.meta.user === call.device.owner && turn.meta.voice_mode === 'normal')) return text('Unavailable here', true);
    if (writeKey) {
      const seen = writes.get(turn) ?? new Set<string>();
      if (seen.has(writeKey)) return text('Already requested. Do not repeat.', true);
      seen.add(writeKey);
      writes.set(turn, seen);
    }
    try {
      const result = await run(turn, call);
      if (context.current === turn && !inactive()) return result;
    } catch {
      // The device may have acted. Never expose upstream errors or retry here.
    }
    return text('Outcome unknown. Do not retry or claim success.', true);
  }
  const home = localHA ? [
    tool('home_devices', 'List exposed lights, fans, media players, thermostats and environmental sensors. Rows: id, name, state, unit, brightness (0-255), volume (0-1), thermostat target. Use exact IDs from a single domain. Brightness and volume are percentages. Temperature uses house units.',
      { action: z.enum(['list', 'on', 'off', 'brightness', 'temperature', 'volume', 'pause', 'resume', 'next', 'previous', 'mute', 'unmute', 'speed']),
        entities: z.array(z.string().regex(/^(?:light|fan|climate|media_player)\.[a-z0-9_]+$/)).min(1).max(32).optional(),
        value: z.number().optional() },
      args => invoke(args.action === 'list' ? undefined : JSON.stringify(args),
        () => post(fetch, 'mentat/home_devices', args, context.signal))),
    tool('house_openings', 'Check all monitored doors, windows and garage for open, unconfirmed and low battery reports.',
      {}, () => invoke(undefined, () => post(fetch, 'services/script/house_openings?return_response', {}, context.signal))),
    tool('request_garage_door', 'Request one opening or closing. Owner phone approval is required for either direction.',
      { direction: z.enum(['open', 'close']) }, args => invoke('garage', () =>
        post(fetch, 'services/script/request_garage_door?return_response', args, context.signal))),
    tool('entertainment', 'Read status, select TV source or Off, adjust volume (audio, direction, room_only), or play a playlist (name, optional owner, target).',
      media, args => {
        const parsed = entertainment.safeParse(args);
        if (!parsed.success) return Promise.resolve(text('Check required fields for this action.', true));
        return invoke(args.action === 'status' ? undefined : JSON.stringify(parsed.data),
          () => post(fetch, 'mentat/entertainment', parsed.data, context.signal));
      }),
  ] : [];
  return createSdkMcpServer({ name: 'house', tools: [...home,
    tool('manage_timer', 'Timers on this device. Start with seconds and optional label. List to get IDs. Update remaining seconds or add signed deltaSeconds. Cancel or update by ID or label.',
      timer, args => {
        const { operation, id, label, seconds, deltaSeconds } = args;
        const duration = seconds !== undefined;
        const delta = deltaSeconds !== undefined;
        const valid = operation === 'start' ? duration && !delta && !id :
          operation === 'update' ? duration !== delta && deltaSeconds !== 0 :
          !duration && !delta && (operation === 'cancel' || (!id && !label));
        if (!valid) return Promise.resolve(text('Invalid timer arguments', true));
        return invoke(operation === 'list' ? undefined : JSON.stringify(args), async (turn, call) => {
          if (call && devices) {
            const outcome = await devices.bridge(call.device.id).dispatch({
              kind: 'manage_timer', operation, ...(id && { id }), ...(label && { label }),
              ...(duration && { seconds }), ...(delta && { deltaSeconds }),
            }).then(outcome => text(outcome.detail), deviceTimerFailure);
            return outcome;
          }
          const satellite = turn.meta.satellite ?? turn.meta.satellite_id;
          if (!satellite) return text('This conversation has no timer device.', true);
          return post(fetch, 'mentat/room_timer', { ...args, satellite }, context.signal);
        });
      }),
  ] });
}
