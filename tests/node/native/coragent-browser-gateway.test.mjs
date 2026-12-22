import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import { request } from 'node:http';
import test from 'node:test';
import { createBrowserGateway } from '../../../apps/agent/transport/browser.mjs';

async function fixture(t) {
  const peer = new EventEmitter();
  const calls = [];
  peer.request = async (...args) => { calls.push(args); return { accepted: true }; };
  peer.isClosed = () => false;
  const identity = { workspace_id: 'ws_test', session_id: 'session-test' };
  const server = createBrowserGateway({ peer, identity, authToken: 'test-token' });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(async () => { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); });
  const port = server.address().port;
  const rpc = (body, headers = {}, path = '/rpc') => new Promise((resolve, reject) => {
    const req = request({ hostname: '127.0.0.1', port, path, method: 'POST', headers: {
      authorization: 'Bearer test-token', 'content-type': 'application/json', ...headers,
    } }, res => { let data = ''; res.on('data', chunk => { data += chunk; }); res.on('end', () => resolve({ status: res.statusCode, body: JSON.parse(data) })); });
    req.on('error', reject); req.end(JSON.stringify(body));
  });
  return { rpc, calls, port, identity, peer, server };
}

test('gateway requires authentication and rejects cross-origin, rebound Host and non-JSON writes', async t => {
  assert.throws(() => createBrowserGateway({}), /auth token/);
  const { rpc, calls } = await fixture(t);
  const body = { id: 'same-input', method: 'input/send', params: { text: 'hello', client_message_id: 'message-1' } };
  for (const [headers, status] of [
    [{ authorization: '' }, 401], [{ authorization: 'Bearer wrong' }, 401],
    [{ origin: 'https://evil.example' }, 403], [{ host: 'evil.example' }, 403],
    [{ 'content-type': 'text/plain' }, 415],
  ]) assert.equal((await rpc(body, headers)).status, status);
  assert.equal(calls.length, 0);
});

test('gateway has one request format, fixed session and caller-owned mutation identity', async t => {
  const { rpc, calls, port, identity } = await fixture(t);
  for (const body of [
    { action: 'prompt', message: 'old', request_id: 'old' },
    { method: 'input/send', params: { text: 'missing identity' } },
    { method: 'workspace/create' },
  ]) assert.equal((await rpc(body)).status, 400);
  assert.equal((await rpc({ method: 'session/read', params: { session_id: 'another' } })).status, 403);
  const body = { id: 'stable', method: 'input/send', params: { text: 'hello', client_message_id: 'message-1' } };
  assert.equal((await rpc(body, { origin: `http://127.0.0.1:${port}` })).status, 200);
  assert.equal((await rpc(body)).status, 200);
  assert.deepEqual(calls, Array.from({ length: 2 }, () => ['input/send', { ...body.params, ...identity, request_id: 'stable' }]));
  assert.equal((await rpc(body, {}, '/requests')).status, 404);
});

test('gateway forwards only canonical Monitor methods and requires stable control identity', async t => {
  const { rpc, calls, identity } = await fixture(t);
  for (const method of ['monitor/list', 'monitor/status', 'monitor/enable', 'monitor/disable']) {
    assert.equal((await rpc({ id: 'removed', method })).status, 400);
  }
  for (const method of ['monitor/task/pause', 'monitor/task/resume', 'monitor/task/cancel', 'monitor/job/cancel']) {
    assert.equal((await rpc({ method })).status, 400);
  }
  const query = { method: 'monitor/jobs', params: { user_task_id: 'task-1', limit: 10 } };
  assert.equal((await rpc(query)).status, 200);
  // A JSON-RPC id on a read is a correlation id only; it must not become request_id.
  const queryWithId = { id: 'read-1', method: 'monitor/overview' };
  assert.equal((await rpc(queryWithId)).status, 200);
  assert.equal((await rpc({ method: 'monitor/overview', params: { request_id: 'x' } })).status, 400);
  const mutation = { id: 'cancel-1', method: 'monitor/task/cancel', params: { user_task_id: 'task-1', expected_revision: 2, jobs: 'keep' } };
  assert.equal((await rpc(mutation)).status, 200);
  assert.deepEqual(calls, [
    [query.method, { ...query.params, ...identity }],
    [queryWithId.method, { ...identity }],
    [mutation.method, { ...mutation.params, ...identity, request_id: mutation.id }],
  ]);
  assert.equal((await rpc({ ...mutation, params: { ...mutation.params, session_id: 'another' } })).status, 403);
});


test('SSE buffers concurrent events and deduplicates at each initial or reconnect snapshot', async t => {
  const { peer, port, identity } = await fixture(t);
  for (const sequence of [1, 10]) {
    let complete, reading;
    const started = new Promise(resolve => { reading = resolve; });
    peer.request = () => { reading(); return new Promise(resolve => { complete = resolve; }); };
    const received = [];
    let done;
    const finished = new Promise(resolve => { done = resolve; });
    const req = request({ hostname: '127.0.0.1', port, path: `/v1/session/${identity.session_id}/events`, headers: { authorization: 'Bearer test-token' } }, res => {
      let text = '';
      res.on('data', chunk => {
        text += chunk;
        let end;
        while ((end = text.indexOf('\n\n')) >= 0) {
          received.push(JSON.parse(text.slice(6, end))); text = text.slice(end + 2);
          if (received.length === 3) done();
        }
      });
    });
    t.after(() => req.destroy()); req.end(); await started;
    const event = value => ({ method: 'session/event', params: { ...identity, cursor: { epoch: 'test', sequence: value } } });
    peer.emit('notification', event(sequence)); // already represented by snapshot
    peer.emit('notification', event(sequence + 1));
    complete({ ...identity, cursor: { epoch: 'test', sequence } });
    // Wait until the HTTP snapshot is visible before emitting the live event.
    for (let i = 0; i < 100 && received.length < 2; i++) await new Promise(resolve => setTimeout(resolve, 5));
    assert.equal(received.length, 2);
    peer.emit('notification', event(sequence + 2));
    await finished;
    assert.deepEqual(received.map(row => row.params.cursor.sequence), [sequence, sequence + 1, sequence + 2]);
    assert.equal(received[0].method, 'session/snapshot');
    req.destroy();
  }
});

test('pending SSE closes on overflow, epoch mismatch, and snapshot failure without retaining a subscriber', async t => {
  const { peer, port, identity, server } = await fixture(t);
  const responses = [];
  server.on('request', (_req, res) => responses.push(res));

  let resolveSnapshot, reading;
  const started = new Promise(resolve => { reading = resolve; });
  peer.request = () => { reading(); return new Promise(resolve => { resolveSnapshot = resolve; }); };
  const req = request({ hostname: '127.0.0.1', port, path: `/v1/session/${identity.session_id}/events`, headers: { authorization: 'Bearer test-token' } });
  req.on('error', () => {});
  const disconnected = new Promise(resolve => { req.once('close', resolve); });
  req.end(); await started;
  peer.emit('notification', { method: 'session/event', params: { ...identity, text: 'x'.repeat(1024 * 1024 + 1) } });
  await disconnected;
  resolveSnapshot({ cursor: { epoch: 'test', sequence: 0 } });

  // Pending event count overflow (1024 entries) also disconnects cleanly.
  let resolveCountSnapshot, countReading;
  const countStarted = new Promise(resolve => { countReading = resolve; });
  peer.request = () => { countReading(); return new Promise(resolve => { resolveCountSnapshot = resolve; }); };
  const countReq = request({ hostname: '127.0.0.1', port, path: `/v1/session/${identity.session_id}/events`, headers: { authorization: 'Bearer test-token' } });
  countReq.on('error', () => {});
  const countClosed = new Promise(resolve => { countReq.once('close', resolve); });
  countReq.end(); await countStarted;
  for (let seq = 1; seq <= 1025; seq++) {
    peer.emit('notification', { method: 'session/event', params: { ...identity, cursor: { epoch: 'test', sequence: seq } } });
  }
  await countClosed;
  resolveCountSnapshot({ cursor: { epoch: 'test', sequence: 0 } });

  // Snapshot failure returns 400 and does not retain the response.
  peer.request = async () => { throw new Error('fixture snapshot failure'); };
  const response = await new Promise((resolve, reject) => {
    const next = request({ hostname: '127.0.0.1', port, path: `/v1/session/${identity.session_id}/events`, headers: { authorization: 'Bearer test-token' } }, res => { res.resume(); res.once('end', () => resolve(res.statusCode)); });
    next.once('error', reject); next.end();
  });
  assert.equal(response, 400);

  // Epoch mismatch closes a live SSE stream cleanly.
  peer.request = async () => ({ ...identity, cursor: { epoch: 'epoch-1', sequence: 1 } });
  const liveReq = request({ hostname: '127.0.0.1', port, path: `/v1/session/${identity.session_id}/events`, headers: { authorization: 'Bearer test-token' } });
  liveReq.on('error', () => {});
  liveReq.end();
  const [liveRes] = await once(liveReq, 'response');
  liveRes.on('error', () => {});
  assert.equal(liveRes.statusCode, 200);
  await once(liveRes, 'data');
  const epochClosed = new Promise(resolve => { liveRes.once('close', resolve); liveRes.once('end', resolve); });
  peer.emit('notification', { method: 'session/event', params: { ...identity, cursor: { epoch: 'epoch-2', sequence: 2 } } });
  await epochClosed;

  let lateWrites = 0;
  for (const res of responses) {
    const orig = res.write.bind(res);
    res.write = (...args) => { lateWrites++; return orig(...args); };
  }
  peer.emit('notification', { method: 'session/event', params: { ...identity, cursor: { epoch: 'epoch-1', sequence: 99 } } });
  assert.equal(lateWrites, 0);
});

test('multi-MiB initial SSE snapshot drains before delivering buffered and live events', async t => {
  const { peer, port, identity } = await fixture(t);
  let complete, reading;
  const started = new Promise(resolve => { reading = resolve; });
  peer.request = () => { reading(); return new Promise(resolve => { complete = resolve; }); };
  const received = [];
  let done;
  const finished = new Promise(resolve => { done = resolve; });
  const req = request({ hostname: '127.0.0.1', port, path: `/v1/session/${identity.session_id}/events`, headers: { authorization: 'Bearer test-token' } }, res => {
    let text = '';
    res.on('data', chunk => {
      text += chunk;
      let end;
      while ((end = text.indexOf('\n\n')) >= 0) {
        received.push(JSON.parse(text.slice(6, end))); text = text.slice(end + 2);
        if (received.length === 2) done();
      }
    });
  });
  t.after(() => req.destroy());
  req.end(); await started;
  peer.emit('notification', { method: 'session/event', params: { ...identity, cursor: { epoch: 'big', sequence: 2 } } });
  complete({ ...identity, blob: 'a'.repeat(1_600_000), cursor: { epoch: 'big', sequence: 1 } });
  await finished;
  assert.equal(received[0].method, 'session/snapshot');
  assert.equal(received[0].params.blob.length, 1_600_000);
  assert.equal(received[1].params.cursor.sequence, 2);
});

test('gateway reports an upstream timeout with its retry metadata', async t => {
  const {rpc, peer} = await fixture(t);
  peer.request = async () => { throw Object.assign(new Error('worker wait expired'), {
    code: 'request_timeout', action_outcome: 'unknown', retry_safe: false,
  }); };
  const {status, body} = await rpc({id: 'control', method: 'turn/interrupt', params: {turn_id: 'turn-1'}});
  assert.equal(status, 504);
  assert.equal(body.error.action_outcome, 'unknown');
  assert.equal(body.error.retry_safe, false);
});
