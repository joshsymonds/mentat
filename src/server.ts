// The HTTP surface: one POST per turn, the response streaming the turn's
// events as NDJSON lines. Registered phone channels also authenticate the installation and voice worker.

import { once } from 'node:events';
import type { IncomingMessage, RequestListener, ServerResponse } from 'node:http';
import { z } from 'zod';

import {
  AtCapacityError,
  EFFORT_LEVELS,
  MODEL_PATTERN,
  type Backend,
  type Effort,
  type Event,
} from './backend.ts';
import type { ClaudeCode } from './claudecode.ts';
import { houseDispatch, isReservedHouseSession, selectsHouseSession, type HouseDispatch } from './house-session.ts';
import type { Logger } from './log.ts';
import { ROUTE_HEADER, type PhoneHub } from './phone-hub.ts';
import { history } from './voice-history.ts';
import type { Device } from './devices.ts';
import { MESSAGE_BYTES } from './prompt-budget.ts';
import { handleMcp, type McpDependencies } from './mcp.ts';
import { parseCallContext, type TokenIssuer } from './voicetoken.ts';
import { errorLine, toWireLine } from './wire.ts';

/** An utterance is tiny; this only stops unbounded request bodies. */
const MAX_REQUEST_BYTES = 1 << 20;

/** The only surface a prepared session may serve: the household speaker. */
const HOUSEHOLD_SURFACE = 'home-assistant';

/**
 * Per-session activity for idle expiry. A session with a turn in flight is
 * never expired: it is skipped in the scan and re-checked at claim time, so a
 * turn that arrives after the scan still spares its session.
 */
export class SessionTracker {
  private readonly sessions = new Map<string, { lastActive: number; activeTurns: number }>();
  private readonly now: () => number;

  constructor(now: () => number = Date.now) {
    this.now = now;
  }

  trackSession(sessionId: string): void {
    const activity = this.sessions.get(sessionId) ?? { lastActive: 0, activeTurns: 0 };
    activity.lastActive = this.now();
    this.sessions.set(sessionId, activity);
  }

  beginTurn(sessionId: string): void {
    const activity = this.sessions.get(sessionId) ?? { lastActive: 0, activeTurns: 0 };
    activity.activeTurns += 1;
    activity.lastActive = this.now();
    this.sessions.set(sessionId, activity);
  }

  endTurn(sessionId: string): void {
    const activity = this.sessions.get(sessionId);
    if (activity !== undefined) {
      activity.activeTurns -= 1;
      activity.lastActive = this.now();
    }
  }

  /** Removes and returns sessions idle longer than maxIdleMs. */
  expireIdle(maxIdleMs: number): string[] {
    const cutoff = this.now() - maxIdleMs;
    const expired: string[] = [];
    for (const [sessionId, activity] of this.sessions) {
      if (activity.activeTurns === 0 && activity.lastActive <= cutoff) {
        this.sessions.delete(sessionId);
        expired.push(sessionId);
      }
    }
    return expired;
  }
}

const workerInput = z.strictObject({
  id: z.string().regex(/^[0-9a-f]{32}$/),
  question: z.string().max(500).refine(q => q.trim() !== '' && !/[\p{Cc}\p{Zl}\p{Zp}]/u.test(q)),
});

interface TurnRequest {
  voiceInput?: z.infer<typeof workerInput>;
  sessionId: string;
  text: string;
  meta?: Record<string, string>;
  effort?: Effort;
  model?: string;
}

/** Server-internal only. The trusted adapter supplies admission outside HTTP. */
export function dispatchHousehold(
  backend: ClaudeCode,
  request: HouseDispatch,
  signal?: AbortSignal,
  historyId?: string,
): Promise<AsyncIterable<Event>> {
  return backend[houseDispatch](request, signal, historyId);
}

export function createHandler(
  backend: Backend,
  tracker: SessionTracker,
  logger: Logger,
  issuer?: TokenIssuer,
  mcp?: McpDependencies,
  hub?: PhoneHub,
): RequestListener {
  return (req, res) => {
    const device = hub?.devices.authenticate(req.headers.authorization);
    if (req.method === 'POST' && req.url === '/v1/wake/verify') {
      if (!hub || device?.kind !== 'phone') { fail(res, 403, 'registered phone required'); return; }
      const controller = new AbortController();
      res.once('close', () => { controller.abort(); });
      void readJsonBody(req, res, 140_000).then(async body => {
        if (body === undefined || res.destroyed) return;
        const result = await hub.verification.claim(hub.arbiter, device, body, controller.signal);
        if (!controller.signal.aborted) sendJson(res, result);
      }).catch((error: unknown) => {
        if (!res.destroyed) fail(res, error instanceof RangeError ? 503 : 400, 'wake unavailable');
      });
      return;
    }
    if (req.method === 'POST' && req.url === '/v1/wake/clip') {
      if (!hub || device?.kind !== 'satellite') { fail(res, 403, 'registered device required'); return; }
      void hub.clips.upload(device, req, res).catch(() => res.destroy());
      return;
    }
    if (req.method === 'POST' && req.url === '/v1/wake/claim') {
      if (!hub || device?.kind !== 'satellite') { fail(res, 403, 'registered device required'); return; }
      const controller = new AbortController();
      res.once('close', () => { controller.abort(); });
      void readJsonBody(req, res, 1024).then(async body => {
        if (body === undefined || res.destroyed) return;
        let source: string | undefined;
        const result = await hub.arbiter.claim(device.id, device.kind, body, controller.signal,
          name => { source = name; });
        if (!controller.signal.aborted) {
          if (source && hub.clips.offer(device, source, result.id, result.won)) {
            res.setHeader('X-Mentat-Wake-Clip', result.id);
          }
          sendJson(res, result);
        }
        if (source && process.env.MENTAT_HISTORY_SOCKET) {
          const fields = z.object({
            confidence: z.number(), quality: z.number().optional(),
            active: z.boolean(), headset: z.boolean(),
          }).safeParse(body);
          if (fields.success) {
            const { confidence, quality, active, headset } = fields.data;
            history({
              session: 'wake-' + result.id, event: 'wake.result', device: source,
              outcome: result.won ? 'won' : 'lost', claim: result.id,
              metrics: { confidence, active, headset, ...(quality !== undefined && { quality }) },
            });
          }
        }
      }).catch((error: unknown) => {
        if (!res.destroyed) fail(res, error instanceof RangeError ? 503 : 400, 'wake unavailable');
      });
      return;
    }
    if (req.method === 'POST' && req.url === '/v1/voice/identity') {
      if (!hub?.worker(req)) { fail(res, 403, 'worker required'); return; }
      void readJsonBody(req, res, 256).then(body => {
        if (body === undefined) return;
        const id: unknown = typeof body === 'object' && body ? Reflect.get(body, 'session_id') : undefined;
        const call = typeof id === 'string' ? hub.devices.call(id) : undefined;
        if (!call) { fail(res, 403, 'unknown call'); return; }
        sendJson(res, { owner: call.device.owner, wake: call.wake });
      }).catch(() => { res.destroy(); });
      return;
    }
    if ((hub || req.headers.authorization !== undefined) && (req.url === '/v1/voice/token' || req.url === '/v1/phone/commands' ||
        req.url === '/v1/phone/results') && device?.kind !== 'phone') {
      fail(res, 403, 'registered phone required'); return;
    }
    if (req.method === 'POST' && req.url === '/v1/voice/token' && issuer !== undefined) {
      handleVoiceToken(backend, tracker, issuer, logger, req, res, hub, device).catch((error: unknown) => {
        logger.error('voice token handler failed', { error: String(error) });
        if (!res.destroyed) {
          res.destroy();
        }
      });
      return;
    }
    if (req.method === 'POST' && req.url === '/v1/conversation') {
      // The last-resort catch: a rejection escaping the handler must never
      // become an unhandledRejection — on Node that exits the process,
      // killing every live session over one bad request.
      handleConversation(backend, tracker, logger, req, res, hub).catch((error: unknown) => {
        logger.error('conversation handler failed', { error: String(error) });
        if (!res.destroyed) {
          res.destroy();
        }
      });
      return;
    }
    if (req.method === 'POST' && req.url === '/v1/prepare') {
      handlePrepare(backend, logger, req, res).catch((error: unknown) => {
        logger.error('prepare handler failed', { error: String(error) });
        if (!res.destroyed) {
          res.destroy();
        }
      });
      return;
    }
    const desktop = req.url === '/v1/desktop/timers' || req.url === '/v1/desktop/timer-results';
    if (desktop ? !device?.wakeOnly : device?.wakeOnly && req.url?.startsWith('/v1/phone/')) {
      fail(res, 403, 'wrong device channel');
      return;
    }
    if (req.url === '/v1/phone/commands' || req.url === '/v1/desktop/timers') {
      if (req.method !== 'GET' || mcp === undefined) {
        fail(res, 404, 'not found');
        return;
      }
      const phoneHeader = req.headers['x-mentat-phone'];
      const hasPhoneHeader = typeof phoneHeader === 'string'
        ? phoneHeader.length > 0
        : Array.isArray(phoneHeader)
          ? phoneHeader.some((value) => value.length > 0)
          : false;
      if (!hasPhoneHeader) {
        fail(res, 403, 'phone header required');
        return;
      }
      (hub && device ? hub.devices.bridge(device.id) : mcp.bridge).attach(res);
      return;
    }
    if (req.url === '/v1/phone/results' || req.url === '/v1/desktop/timer-results') {
      if (req.method !== 'POST' || mcp === undefined) {
        fail(res, 404, 'not found');
        return;
      }
      readJsonBody(req, res).then((body) => {
        if (body === undefined) {
          return;
        }
        if (!isPhoneResult(body)) {
          fail(res, 400, 'id, status, and detail are required');
          return;
        }
        (hub && device ? hub.devices.bridge(device.id) : mcp.bridge).complete(body);
        res.writeHead(204);
        res.end();
      }).catch((error: unknown) => {
        logger.error('phone result handler failed', { error: String(error) });
        if (!res.destroyed) {
          res.destroy();
        }
      });
      return;
    }
    if (req.url === '/mcp') {
      if (req.method === 'GET' || req.method === 'DELETE') {
        res.writeHead(405, { 'content-type': 'application/json' });
        res.end(JSON.stringify({
          jsonrpc: '2.0',
          error: { code: -32000, message: 'Method not allowed.' },
          id: null,
        }) + '\n');
        return;
      }
      if (req.method !== 'POST' || mcp === undefined) {
        fail(res, 404, 'not found');
        return;
      }
      readJsonBody(req, res).then((body) => {
        if (body !== undefined) {
          const route = req.headers[ROUTE_HEADER];
          if (route === undefined) return handleMcp(mcp, req, res, body);
          const call = typeof route === 'string' ? hub?.devices.callForRoute(route) : undefined;
          if (!hub || !call) { fail(res, 403, 'invalid phone route'); return; }
          return handleMcp({ ...mcp, bridge: hub.devices.bridge(call.device.id),
            everydayOnly: call.limited }, req, res, body);
        }
        return undefined;
      }).catch((error: unknown) => {
        logger.error('MCP handler failed', { error: String(error) });
        if (!res.headersSent && !res.destroyed) {
          fail(res, 500, 'internal');
        } else if (!res.destroyed) {
          res.destroy();
        }
      });
      return;
    }
    if (req.method === 'GET' && req.url === '/healthz') {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end('{"status":"ok"}\n');
      return;
    }
    res.writeHead(404, { 'content-type': 'application/json' });
    res.end('{"error":"not found"}\n');
  };
}

async function handleConversation(
  backend: Backend,
  tracker: SessionTracker,
  logger: Logger,
  req: IncomingMessage,
  res: ServerResponse,
  hub?: PhoneHub,
): Promise<void> {
  const parsed = await readTurnRequest(req, res);
  if (parsed === undefined) {
    return; // response already written (or the client is gone)
  }

  let historyId: string | undefined;
  if (parsed.voiceInput && (!hub || !parsed.sessionId.startsWith('voice-android-') ||
      parsed.meta?.voice_mode !== 'normal' || parsed.meta.voice_language !== 'en')) {
    fail(res, 403, 'ineligible voice input'); return;
  }
  if (hub && (parsed.sessionId.startsWith('voice-android-') || parsed.meta?.surface === 'voice')) {
    const call = hub.devices.call(parsed.sessionId);
    if (!hub.worker(req) || !call || parsed.meta?.surface !== 'voice') {
      fail(res, 403, 'unregistered voice turn'); return;
    }
    const turnId = parsed.meta.turn_id ?? parsed.voiceInput?.id;
    if (!turnId || !/^[a-f0-9]{32}$/.test(turnId) || (parsed.voiceInput && parsed.voiceInput.id !== turnId)) {
      fail(res, 400, 'invalid voice turn id'); return;
    }
    if (!hub.devices.claimTurn(parsed.sessionId, turnId)) {
      fail(res, 409, 'voice turn unavailable'); return;
    }
    parsed.meta.user = call.device.owner;
    const id = req.headers['x-mentat-turn'];
    if (typeof id === 'string' && /^[a-f0-9]{32}$/.test(id)) historyId = id;
    // The phone never chooses the model, route, permissions or owner.
    delete parsed.model;
  }

  const tailscaleUser = req.headers['tailscale-user-login'];
  if (typeof tailscaleUser === 'string' && tailscaleUser !== '') {
    logger.info('turn received', { session_id: parsed.sessionId, tailscale_user: tailscaleUser });
  }

  // Aborts the turn the moment the client disconnects — even while the
  // backend is silently waiting on the model — so the child is interrupted
  // promptly instead of at the next event.
  const abort = new AbortController();
  res.on('close', () => {
    abort.abort();
  });

  tracker.beginTurn(parsed.sessionId);
  try {
    let stream: AsyncIterable<Event>;
    try {
      stream = await backend.converse({
        sessionId: parsed.sessionId,
        text: parsed.text,
        ...(historyId && { historyId }),
        ...(parsed.voiceInput && { voiceInput: parsed.voiceInput }),
        signal: abort.signal,
        ...(parsed.meta !== undefined && { meta: parsed.meta }),
        ...(parsed.effort !== undefined && { effort: parsed.effort }),
        ...(parsed.model !== undefined && { model: parsed.model }),
      });
    } catch (error) {
      logger.error('backend refused turn', {
        session_id: parsed.sessionId,
        error: String(error),
      });
      if (error instanceof AtCapacityError) {
        fail(res, 503, 'at capacity, retry shortly');
      } else {
        fail(res, 502, 'backend refused the turn');
      }
      return;
    }
    await streamEvents(res, stream);
  } finally {
    tracker.endTurn(parsed.sessionId);
  }
}

/** Reads and validates the turn request, writing the failure response itself
 * (and returning undefined) when the body is unusable. */
async function readTurnRequest(
  req: IncomingMessage,
  res: ServerResponse,
): Promise<TurnRequest | undefined> {
  const body = await readJsonBody(req, res);
  if (body === undefined) {
    return undefined;
  }
  if (body === null || typeof body !== 'object') {
    fail(res, 400, 'invalid JSON body');
    return undefined;
  }
  const record = body as Record<string, unknown>;
  const sessionId = record.session_id;
  const text = record.text;
  if (typeof sessionId !== 'string' || sessionId === '' || typeof text !== 'string' || text === '') {
    fail(res, 400, 'session_id and text are required');
    return undefined;
  }
  if (Buffer.byteLength(text) > MESSAGE_BYTES) {
    fail(res, 413, 'turn exceeds byte limit');
    return undefined;
  }
  if (isReservedHouseSession(sessionId)) {
    fail(res, 400, 'reserved household session');
    return undefined;
  }
  const options = readSpawnOptions(record, res);
  if (options === undefined) {
    return undefined;
  }
  const input = workerInput.optional().safeParse(record.voice_input);
  if (!input.success || (input.data && !text.endsWith('\n\nQuestion:\n' + input.data.question))) {
    fail(res, 400, 'invalid voice input');
    return undefined;
  }
  const meta = parseMeta(record.meta);
  return {
    sessionId,
    text,
    ...(input.data && { voiceInput: input.data }),
    ...(meta !== undefined && { meta }),
    ...options,
  };
}

/** The effort and model a turn or prepare request may fix for its session's spawn. */
interface SpawnOptions {
  effort?: Effort;
  model?: string;
}

/** Validates the optional effort and model, writing the failure response itself
 * (and returning undefined) when either is malformed. */
function readSpawnOptions(
  record: Record<string, unknown>,
  res: ServerResponse,
): SpawnOptions | undefined {
  const effort = record.effort;
  if (effort !== undefined && (typeof effort !== 'string' || !EFFORT_LEVELS.has(effort))) {
    fail(res, 400, 'effort must be one of low|medium|high|xhigh|max');
    return undefined;
  }
  const model = record.model;
  if (model !== undefined && (typeof model !== 'string' || !MODEL_PATTERN.test(model))) {
    fail(res, 400, 'model must be a short model alias or id');
    return undefined;
  }
  return {
    ...(effort !== undefined && { effort: effort as Effort }),
    ...(model !== undefined && { model }),
  };
}

/** A backend that can spawn a house session ahead of its first turn. */
interface SessionPreparer {
  prepare(request: { meta: Record<string, string>; effort?: Effort; model?: string }): Promise<void>;
}

/**
 * Answers POST /v1/prepare: asks the backend to spawn the house session ahead
 * of the household's next turn. The response is 202 without waiting for the
 * spawn; a failed spawn is logged, and the next turn spawns on demand.
 */
async function handlePrepare(
  backend: Backend,
  logger: Logger,
  req: IncomingMessage,
  res: ServerResponse,
): Promise<void> {
  const prepare = (backend as Backend & Partial<SessionPreparer>).prepare;
  if (prepare === undefined) {
    fail(res, 404, 'not found');
    return;
  }
  const body = await readJsonBody(req, res);
  if (body === undefined) {
    return; // response already written (or the client is gone)
  }
  if (body === null || typeof body !== 'object') {
    fail(res, 400, 'invalid JSON body');
    return;
  }
  const record = body as Record<string, unknown>;
  const meta = parseMeta(record.meta);
  if (selectsHouseSession(record) || (meta !== undefined && selectsHouseSession(meta))) {
    fail(res, 400, 'reserved household session');
    return;
  }
  if (meta?.surface !== HOUSEHOLD_SURFACE) {
    fail(res, 400, 'meta.surface must be home-assistant');
    return;
  }
  const options = readSpawnOptions(record, res);
  if (options === undefined) {
    return;
  }
  prepare.call(backend, { meta, ...options }).catch((error: unknown) => {
    logger.error('session prepare failed', { error: String(error) });
  });
  res.writeHead(202);
  res.end();
}

// The call context in the body only colours the greeting, so a body that is
// empty or does not parse still gets a token — never a failed call.
interface VoiceSessionPrestarter {
  prestartVoiceSession(sessionId: string, driving: boolean): Promise<boolean>;
}

async function handleVoiceToken(
  backend: Backend,
  tracker: SessionTracker,
  issuer: TokenIssuer,
  logger: Logger,
  req: IncomingMessage,
  res: ServerResponse,
  hub?: PhoneHub,
  device?: Device,
): Promise<void> {
  const chunks: Buffer[] = [];
  let size = 0;
  try {
    for await (const chunk of req) {
      const buffer = chunk as Buffer;
      size += buffer.length;
      if (size > MAX_REQUEST_BYTES) {
        fail(res, 413, 'request body too large');
        return;
      }
      chunks.push(buffer);
    }
  } catch {
    res.destroy();
    return;
  }
  let body: unknown;
  try {
    body = size > 0 ? (JSON.parse(Buffer.concat(chunks).toString('utf8')) as unknown) : undefined;
  } catch {
    logger.warn('voice token body is not JSON; issuing without call context');
  }
  try {
    const wake = req.headers['x-mentat-wake'];
    if (wake !== undefined && (typeof wake !== 'string' || !hub || !device || !hub.arbiter.consume(device.id, wake))) {
      fail(res, 403, 'wake grant unavailable'); return;
    }
    const context = parseCallContext(body);
    const issued = issuer.issue(context);
    const sessionId = `voice-${issued.room}`;
    if (isReservedHouseSession(sessionId)) {
      throw new Error('reserved household room');
    }
    if (hub && device) {
      hub.devices.bind(sessionId, device, wake !== undefined, context?.driving === true, context?.timeZone);
      tracker.trackSession(sessionId);
      if (device.owner === 'josh') history({
        session: sessionId, event: 'session.bound', device: device.id,
        outcome: wake ? 'wake' : 'manual', ...(typeof wake === 'string' && { claim: wake }),
      });
    }
    const prestart = (backend as Backend & Partial<VoiceSessionPrestarter>).prestartVoiceSession;
    if (prestart !== undefined) {
      try {
        if (await prestart.call(backend, sessionId, context?.driving === true)) {
          tracker.trackSession(sessionId);
        }
      } catch (error) {
        logger.warn('voice session pre-start failed', {
          session_id: sessionId,
          error: String(error),
        });
      }
    }
    const grant = JSON.stringify(issued) + '\n';
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(grant);
  } catch (error) {
    logger.error('voice token issuance failed', { error: String(error) });
    fail(res, 500, 'internal');
  }
}

function sendJson(res: ServerResponse, value: object): void {
  res.writeHead(200, { 'content-type': 'application/json', 'cache-control': 'no-store' });
  res.end(JSON.stringify(value));
}

async function readJsonBody(
  req: IncomingMessage,
  res: ServerResponse,
  maxBytes = MAX_REQUEST_BYTES,
): Promise<unknown> {
  const chunks: Buffer[] = [];
  let size = 0;
  try {
    for await (const chunk of req) {
      const buffer = chunk as Buffer;
      size += buffer.length;
      if (size > maxBytes) {
        fail(res, 413, 'request body too large');
        return undefined;
      }
      chunks.push(buffer);
    }
  } catch {
    res.destroy();
    return undefined;
  }

  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8')) as unknown;
  } catch {
    fail(res, 400, 'invalid JSON body');
    return undefined;
  }
}

function isPhoneResult(
  value: unknown,
): value is { id: string; status: 'ok' | 'error'; detail: string; payload?: Record<string, unknown> } {
  if (value === null || typeof value !== 'object') {
    return false;
  }
  const record = value as Record<string, unknown>;
  return (
    typeof record.id === 'string' &&
    record.id !== '' &&
    (record.status === 'ok' || record.status === 'error') &&
    typeof record.detail === 'string' &&
    (record.payload === undefined ||
      (record.payload !== null && typeof record.payload === 'object' && !Array.isArray(record.payload)))
  );
}

function parseMeta(value: unknown): Record<string, string> | undefined {
  if (value === null || value === undefined || typeof value !== 'object') {
    return undefined;
  }
  const meta: Record<string, string> = {};
  for (const [key, entry] of Object.entries(value)) {
    if (typeof entry === 'string') {
      meta[key] = entry;
    }
  }
  return meta;
}

/**
 * Writes a turn's events as NDJSON lines. A mid-stream failure becomes a
 * terminal {"kind":"error"} line: by then the 200 header has shipped, so
 * in-band delivery is the only honest option. A closed response stops
 * consumption (the turn's abort signal has already interrupted the backend);
 * a full write buffer pauses consumption until the socket drains.
 */
async function streamEvents(res: ServerResponse, stream: AsyncIterable<Event>): Promise<void> {
  res.writeHead(200, { 'content-type': 'application/x-ndjson' });
  res.flushHeaders();
  try {
    for await (const event of stream) {
      if (res.destroyed) {
        return;
      }
      const line = toWireLine(event);
      if (line !== null && !res.write(line + '\n')) {
        await Promise.race([once(res, 'drain'), once(res, 'close')]);
      }
    }
  } catch (error) {
    if (!res.destroyed) {
      res.write(errorLine(error instanceof Error ? error.message : String(error)) + '\n');
    }
  } finally {
    res.end();
  }
}

function fail(res: ServerResponse, status: number, message: string): void {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify({ error: message }) + '\n');
}
