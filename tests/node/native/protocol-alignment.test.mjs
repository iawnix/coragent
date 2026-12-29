import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { EventEmitter, once } from 'node:events';
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { request } from 'node:http';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import test from 'node:test';
import { createBrowserGateway } from '../../../apps/agent/transport/browser.mjs';
import { formatMonitor, taskStateLabel } from '../../../apps/agent/terminal/commands/monitor.mjs';
import { createRelayServer } from '../../../apps/relay/server.mjs';
import { LINK_PROTOCOL } from '../../../packages/link/protocol.mjs';

const ROOT = resolve(import.meta.dirname, '../../..');

test('H6: browser gateway filters SSE notifications to its own workspace and session', async (t) => {
  const peer = new EventEmitter();
  peer.request = async () => ({ workspace_id: 'ws_a', session_id: 'sess_1', messages: [], cursor: { epoch: 'e1', sequence: 0 } });
  peer.isClosed = () => false;
  const identity = { workspace_id: 'ws_a', session_id: 'sess_1' };
  const server = createBrowserGateway({ peer, identity, authToken: 'secret-token' });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((done) => server.close(done));
  });

  const port = server.address().port;
  const received = [];
  const req = request(
    {
      hostname: '127.0.0.1',
      port,
      path: `/v1/session/${identity.session_id}/events`,
      method: 'GET',
      headers: { authorization: 'Bearer secret-token' },
    },
  );
  req.end();
  const [res] = await once(req, 'response');
  assert.equal(res.statusCode, 200);
  res.setEncoding('utf8');
  let buffer = '';
  const waitForCount = (expected) => new Promise((done) => {
    const check = () => {
      if (received.length >= expected) done();
    };
    res.on('data', (chunk) => {
      buffer += chunk;
      for (const frame of buffer.split('\n\n')) {
        if (!frame.startsWith('data: ')) continue;
        received.push(JSON.parse(frame.slice(6)));
      }
      buffer = buffer.slice(buffer.lastIndexOf('\n\n') + 2);
      check();
    });
    check();
  });

  const got = waitForCount(5);
  // Emit cross-session & cross-workspace events (must be dropped), unscoped monitor/change (must be redacted), + matching events (must arrive).
  await new Promise((r) => setTimeout(r, 30));
  peer.emit('notification', { method: 'monitor/event', params: { workspace_id: 'ws_a', event: { session_id: 'sess_other', id: 'e1' } } });
  peer.emit('notification', { method: 'monitor/event', params: { workspace_id: 'ws_other', event: { session_id: 'sess_1', id: 'e2' } } });
  peer.emit('notification', { method: 'monitor/change', params: { workspace_id: 'ws_a', session_id: 'sess_other', job_id: 'job_other', state: 'failed', kind: 'job' } });
  peer.emit('notification', { method: 'monitor/change', params: { workspace_id: 'ws_a', session_id: null, job_id: 'job_secret', user_task_id: 'task_9', state: 'failed', kind: 'job', cursor: { epoch: 'e1', sequence: 2 } } });
  peer.emit('notification', { method: 'monitor/change', params: { workspace_id: 'ws_a', session_id: 'sess_1', job_id: 'job_own', state: 'failed', kind: 'job', cursor: { epoch: 'e1', sequence: 3 } } });
  peer.emit('notification', { method: 'session/event', params: { workspace_id: 'ws_a', session_id: 'sess_other' } });
  peer.emit('notification', { method: 'session/event', params: { workspace_id: 'ws_a', session_id: 'sess_other', frame: {} } });
  peer.emit('notification', { method: 'monitor/event', params: { workspace_id: 'ws_a', event: { session_id: 'sess_1', id: 'e_match' } } });
  peer.emit('notification', { method: 'session/event', params: { workspace_id: 'ws_a', session_id: 'sess_1', cursor: { epoch: 'e1', sequence: 1 } } });
  await got;
  req.destroy();

  assert.equal(received.length, 5);
  assert.equal(received[0].method, 'session/snapshot');
  assert.equal(received[1].method, 'monitor/change');
  assert.equal(received[1].params.kind, 'workspace');
  assert.equal(received[1].params.job_id, null);
  assert.equal(received[1].params.user_task_id, null);
  assert.equal(received[1].params.state, null);
  assert.equal(received[2].method, 'monitor/change');
  assert.equal(received[2].params.session_id, 'sess_1');
  assert.equal(received[2].params.job_id, 'job_own');
  assert.equal(received[3].method, 'monitor/event');
  assert.equal(received[3].params.event.id, 'e_match');
  assert.equal(received[4].method, 'session/event');
  assert.equal(received[4].params.session_id, 'sess_1');
});

test('H5: Host Link accepts http://[::1]:port as loopback without rejecting scheme', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'coragent-link-ipv6-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const tokenFile = join(dir, 'token');
  writeFileSync(tokenFile, 'clh_invalid_token_for_url_test\n', { mode: 0o600 });
  chmodSync(tokenFile, 0o600);

  const child = spawn(
    process.execPath,
    [
      resolve(ROOT, 'apps/agent/transport/link.mjs'),
      '--relay-url', 'http://[::1]:1',
      '--token-file', tokenFile,
      '--socket-path', join(dir, 'host.sock'),
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] },
  );
  let stderr = '';
  child.stderr.on('data', (chunk) => { stderr += chunk.toString('utf8'); });
  const [code] = await once(child, 'exit');
  assert.notEqual(code, 0);
  // Must pass the loopback HTTPS check and fail on token validation instead.
  assert.doesNotMatch(stderr, /must use HTTPS except on loopback/);
  assert.match(stderr, /Host token file is invalid|Host token is malformed|ECONNREFUSED|connect/i);
});

test('M7 & L1: Relay negotiates coragent-link.v1 subprotocol and enforces UTF-16 deviceName limit', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'coragent-relay-proto-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const relay = createRelayServer({
    statePath: join(dir, 'relay.sqlite'),
    listenHost: '127.0.0.1',
    port: 0,
    publicUrl: 'http://127.0.0.1:8788',
    logger: { info() {}, warn() {}, error() {} },
    heartbeatMs: 60_000,
  });
  const address = await relay.start();
  t.after(() => relay.close());

  const enroll = relay.store.createEnrollment({ ttlSeconds: 300 });
  const hostId = randomUUID();
  const host = relay.store.redeemEnrollment({ code: enroll.code, hostId, name: 'Test Host' });

  // L1: 41 surrogate-pair emoji = 41 code points but 82 UTF-16 code units -> must be rejected by store
  const pairing = relay.store.createPairing(hostId, { ttlSeconds: 300 });
  assert.throws(
    () => relay.store.redeemPairing({ code: pairing.code, deviceName: '🧪'.repeat(41) }),
    /1 to 80/,
  );

  // M7: WebSocket upgrade selects LINK_PROTOCOL even when client offers an alternate subprotocol first
  const { default: WebSocket } = await import('ws');
  const ws = new WebSocket(`ws://127.0.0.1:${address.port}/v1/link`, ['other.v1', LINK_PROTOCOL], {
    headers: { authorization: `Bearer ${host.hostToken}` },
  });
  await once(ws, 'open');
  assert.equal(ws.protocol, LINK_PROTOCOL);
  ws.close();
  await once(ws, 'close');
});

test('M5: Durable plugin runtime does not expose unsupported CompactionTask on host.pi', async () => {
  const { readFileSync } = await import('node:fs');
  const src = readFileSync(resolve(ROOT, 'apps/agent/plugins/runtime.mjs'), 'utf8');
  assert.doesNotMatch(src, /CompactionTask/);
});

test('M8 & L3: monitor formatter shows latest_result_receipt_ref and drops phantom recovering state', () => {
  assert.equal(taskStateLabel('recovering'), 'Unknown');
  const detail = formatMonitor('monitor/job/read', {
    job: {
      job_id: 'job_9',
      state: 'succeeded',
      collection_state: 'complete',
      user_task_id: 'task_1',
      platform: 'local',
      latest_result_receipt_ref: 'job_result_9',
      artifact_refs: ['art_1', 'art_2'],
    },
  });
  assert.match(detail, /Receipt ref: job_result_9/);
  assert.match(detail, /Artifacts: art_1, art_2/);
});

test('dev audit: initial_submission_retry formatting, continuation retrying state, and structured gateway errors', async (t) => {
  const { projectMonitorContinuation } = await import('../../../apps/agent/tasks/projection.mjs');
  const runsText = formatMonitor('monitor/runs', {
    items: [{ run_id: '7', state: 'done', reason: 'initial_submission_retry', generation_count: 1 }],
    next_cursor: null,
  });
  assert.match(runsText, /Retry initial response/);
  assert.deepEqual(
    projectMonitorContinuation(null, {}, Date.now(), { exhausted: false, next_retry_at: new Date(Date.now() + 5000).toISOString() }),
    { state: 'retrying' },
  );
  assert.deepEqual(projectMonitorContinuation(null, {}, Date.now(), { exhausted: true, next_retry_at: null }), { state: 'idle' });

  const peer = new EventEmitter();
  peer.request = async () => ({ accepted: true });
  peer.isClosed = () => false;
  const server = createBrowserGateway({ peer, identity: { workspace_id: 'ws_a', session_id: 'sess_1' }, authToken: 'tok' });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(async () => { server.closeAllConnections(); await new Promise(done => server.close(done)); });
  const req = request({ hostname: '127.0.0.1', port: server.address().port, path: '/rpc', method: 'POST', headers: { authorization: 'Bearer wrong' } });
  req.end();
  const [res] = await once(req, 'response');
  let raw = '';
  for await (const chunk of res) raw += chunk;
  const payload = JSON.parse(raw);
  assert.equal(res.statusCode, 401);
  assert.equal(typeof payload.error, 'object');
  assert.equal(payload.error.code, 'unauthorized');
  assert.equal(typeof payload.error.message, 'string');
});
