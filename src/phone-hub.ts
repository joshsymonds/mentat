import { timingSafeEqual } from 'node:crypto';
import { readFileSync } from 'node:fs';
import type { IncomingMessage, RequestListener } from 'node:http';

import { DeviceRegistry } from './devices.ts';
import type { Logger } from './log.ts';
import { PhoneVerification } from './verify-phone.ts';
import { WakeClips } from './wake-clips.ts';
import { WakeArbiter } from './wake.ts';

export const ROUTE_HEADER = 'x-mentat-route';

export class PhoneHub {
  readonly verification: PhoneVerification;
  readonly devices: DeviceRegistry;
  readonly clips = new WakeClips();
  readonly arbiter = new WakeArbiter();
  readonly #worker: Buffer;

  constructor(config: unknown, workerToken: string, logger: Logger, verifierSocket = '') {
    this.verification = new PhoneVerification(verifierSocket);
    this.devices = new DeviceRegistry(config, logger);
    if (!/^[0-9a-f]{64}$/.test(workerToken) || this.devices.authenticate('Bearer ' + workerToken)) {
      throw new Error('Expected a separate voice worker credential');
    }
    this.#worker = Buffer.from(workerToken);
  }

  worker(req: IncomingMessage): boolean {
    const token = req.headers['x-mentat-worker'];
    return typeof token === 'string' && /^[0-9a-f]{64}$/.test(token) &&
      timingSafeEqual(this.#worker, Buffer.from(token));
  }

  close(): void {
    this.verification.close();
    this.clips.close();
    this.arbiter.close();
    this.devices.close();
  }
}

export function loadPhones(env: NodeJS.ProcessEnv, logger: Logger): PhoneHub | undefined {
  const config = env.MENTAT_DEVICES_FILE;
  const worker = env.MENTAT_WORKER_KEY_FILE;
  if (config === undefined && worker === undefined) return undefined;
  try {
    if (!config || !worker) throw new Error();
    return new PhoneHub(JSON.parse(readFileSync(config, 'utf8')), readFileSync(worker, 'utf8').trim(), logger, env.MENTAT_VERIFY_SOCKET);
  } catch {
    // JSON.parse can quote credentials in its error.
    throw new Error('Invalid or missing device registry or worker credential');
  }
}

// Expose only this listener to phones. The general handler also serves
// trusted local chat, worker and MCP clients that never present a phone key.
const phonePaths = new Set([
  'POST /v1/wake/verify', 'POST /v1/voice/token',
  'GET /v1/desktop/timers', 'POST /v1/desktop/timer-results',
  'GET /v1/phone/commands', 'POST /v1/phone/results',
]);

export function phoneIngress(hub: PhoneHub, handler: RequestListener): RequestListener {
  return (req, res) => {
    if (!phonePaths.has((req.method ?? '') + ' ' + (req.url ?? ''))) {
      res.writeHead(404).end();
      return;
    }
    const device = hub.devices.authenticate(req.headers.authorization);
    const timer = req.url === '/v1/desktop/timers' || req.url === '/v1/desktop/timer-results';
    if (device?.kind !== 'phone' || (timer && !device.wakeOnly) || (device.wakeOnly && !timer && req.url !== '/v1/wake/verify' &&
        (req.url !== '/v1/voice/token' || !req.headers['x-mentat-wake']))) {
      res.writeHead(403).end();
      return;
    }
    handler(req, res);
  };
}
