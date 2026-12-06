import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { createRelayServer } from '../../../apps/relay/server.mjs';
import { LINK_PATH, LINK_PROTOCOL } from '../../../packages/link/protocol.mjs';

const requireRelayDependency = createRequire(new URL('../../../apps/relay/package.json', import.meta.url));
const WebSocket = requireRelayDependency('ws');

test('Relay rate-limits redeem endpoints and disconnects live sockets on out-of-band host/device revocation', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'relay-batch-c-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const relay = createRelayServer({
    statePath: join(dir, 'relay.sqlite'),
    listenHost: '127.0.0.1',
    port: 0,
    publicUrl: 'http://127.0.0.1:8788',
    logger: { info() {}, warn() {}, error() {} },
    heartbeatMs: 60_000,
    redeemRateLimit: { maxAttempts: 2, windowMs: 60_000 },
  });
  const address = await relay.start();
  t.after(() => relay.close());
  const baseUrl = `http://127.0.0.1:${address.port}`;
  const wsUrl = `ws://127.0.0.1:${address.port}${LINK_PATH}`;

  const enrollment = relay.store.createEnrollment({ ttlSeconds: 60 });
  const enrolled = relay.store.redeemEnrollment({ code: enrollment.code, hostId: '11111111-1111-4111-8111-111111111111', name: 'host-1' });
  const pairing = relay.store.createPairing(enrolled.hostId, { ttlSeconds: 60 });
  const paired = relay.store.redeemPairing({ code: pairing.code, deviceName: 'phone-1' });

  // Rate-limit on POST /v1/pairings/redeem (2 allowed, 3rd gets 429 + retry-after)
  for (let i = 0; i < 2; i++) {
    const res = await fetch(`${baseUrl}/v1/pairings/redeem`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ code: 'INVALID1', deviceName: 'attacker' }),
    });
    assert.equal(res.status, 400);
  }
  const limited = await fetch(`${baseUrl}/v1/pairings/redeem`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ code: 'INVALID2', deviceName: 'attacker' }),
  });
  assert.equal(limited.status, 429);
  assert.ok(Number(limited.headers.get('retry-after')) >= 1);

  // Connect live Host + Device WebSockets, then revoke Device out-of-band and recheck
  const hostWs = new WebSocket(wsUrl, LINK_PROTOCOL, { headers: { authorization: `Bearer ${enrolled.hostToken}` } });
  await new Promise((ok, fail) => { hostWs.once('open', ok); hostWs.once('error', fail); });
  t.after(() => hostWs.terminate());

  const devWs = new WebSocket(wsUrl, LINK_PROTOCOL, { headers: { authorization: `Bearer ${paired.deviceToken}` } });
  await new Promise((ok, fail) => { devWs.once('open', ok); devWs.once('error', fail); });
  t.after(() => devWs.terminate());

  const devClosed = new Promise(resolveClose => devWs.once('close', code => resolveClose(code)));
  relay.store.revokeDevice(enrolled.hostId, paired.deviceId);
  relay.recheckAuthorizations();
  assert.equal(await devClosed, 4003);

  // Rotate Host token out-of-band and recheck -> live Host WebSocket closes with 4003
  const hostClosed = new Promise(resolveClose => hostWs.once('close', code => resolveClose(code)));
  relay.store.rotateHostToken(enrolled.hostId);
  relay.recheckAuthorizations();
  assert.equal(await hostClosed, 4003);
});
