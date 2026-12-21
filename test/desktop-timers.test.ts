import { createServer } from 'node:http';
import { expect, it } from 'vitest';
import { PhoneHub, phoneIngress } from '../src/phone-hub.ts';
import { nullLogger } from '../src/log.ts';

it('admits only wake-only installations to the desktop timer stream and rejects all non-timer commands', async () => {
  const desktop = '1'.repeat(64);
  const phone = '2'.repeat(64);
  const hub = new PhoneHub([
    { kind: 'phone', id: 'desktop', owner: 'josh', token: desktop, wakeOnly: true },
    { kind: 'phone', id: 'phone', owner: 'josh', token: phone },
  ], '3'.repeat(64), nullLogger);
  const server = createServer(phoneIngress(hub, (_, res) => { res.writeHead(204).end(); }));
  try {
    await new Promise<void>(done => server.listen(0, '127.0.0.1', done));
    const addr = server.address();
    if (!addr || typeof addr === 'string') throw Error('Bad address');
    const port = addr.port;
    async function get(path: string, token: string) {
      return (await fetch('http://127.0.0.1:' + String(port) + '/v1/' + path,
        { headers: { Authorization: 'Bearer ' + token } })).status;
    }
    expect(await get('desktop/timers', phone)).toBe(403);
    expect(await get('desktop/timers', desktop)).toBe(204);
    expect(await get('phone/commands', desktop)).toBe(403);
    await expect(hub.devices.bridge('desktop').dispatch({ kind: 'location' })).rejects.toThrow('timer only');
  } finally {
    hub.close();
    server.closeAllConnections();
    server.close();
  }
});
