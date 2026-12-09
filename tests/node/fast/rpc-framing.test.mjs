import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import { createRpcPeer, MAX_CHUNKED_MESSAGE_BYTES, MAX_FRAME_BYTES } from '../../../apps/agent/transport/host-client.mjs';

function pair(t, handler) {
  const upstream = new PassThrough({ highWaterMark: 4096 });
  const downstream = new PassThrough({ highWaterMark: 4096 });
  const close = () => { upstream.destroy(); downstream.destroy(); };
  const server = createRpcPeer({ readable: upstream, writable: downstream, close }, { onRequest: handler });
  const client = createRpcPeer({ readable: downstream, writable: upstream, close });
  t.after(close);
  return { server, client, upstream, downstream };
}

test('large history and a single large Unicode entry round-trip in bounded ordered frames', async t => {
  const text = '分子🧪'.repeat(Math.ceil(MAX_FRAME_BYTES / 10));
  const expected = { entries: [{ id: 1, text }], docs: {} };
  assert.ok(Buffer.byteLength(JSON.stringify(expected)) > MAX_FRAME_BYTES);
  const { client, downstream } = pair(t, async method => method === 'large' ? expected : { small: true });
  let frameBytes = 0, count = 0;
  downstream.on('data', chunk => {
    for (const byte of chunk) {
      if (byte === 10) { assert.ok(frameBytes <= MAX_FRAME_BYTES); frameBytes = 0; count++; }
      else frameBytes++;
    }
  });
  const [large, small] = await Promise.all([client.request('large'), client.request('small')]);
  assert.deepEqual(large, expected); assert.deepEqual(small, { small: true }); assert.ok(count > 2);
});

test('fragment ordering, declared length, and chunk count bounds close the connection', async t => {
  for (const change of [
    { index: 1 },
    { bytes: 100, final: true },
    { bytes: MAX_CHUNKED_MESSAGE_BYTES + 1, final: false },
    { index: 2048, final: true },
  ]) {
    const { client, downstream } = pair(t, async () => new Promise(() => {}));
    const waiting = client.request('pending');
    downstream.write(JSON.stringify({ chunk: { id: 'fixture', index: 0, bytes: 2, final: true, data: 'e30=', ...change } }) + '\n');
    await assert.rejects(waiting, { code: 'connection_closed' });
  }
});

test('large client requests remain bounded before reaching a handler', async t => {
  const { client } = pair(t, () => assert.fail('oversized request dispatched'));
  await assert.rejects(client.request('input/send', { text: 'x'.repeat(MAX_FRAME_BYTES) }), { code: 'frame_too_large' });
});

test('Host attach and reconnect preserve a history exceeding one frame', async t => {
  const { createHostSessions } = await import('../../../apps/agent/host/sessions.mjs');
  const { createViewReplica } = await import('../../../apps/agent/transport/view-stream.mjs');
  const session = { workspace_id:'w',session_id:'s' }, clients = new Set();
  const entries = [{id:1,kind:'pi.user',model:[{role:'user',content:'x'.repeat(MAX_FRAME_BYTES)}]}];
  let publish, view = { entries, docs:{} };
  const host = createHostSessions({ clients,epoch:'fixture',workspace:async()=>{},sessionBackend:{
    setEventHandler(handler) { publish = handler; },
    async readSession() { return { session,snapshot:{messages:[]},view }; },
  } });
  const connect = () => {
    const record = { subscriptions:new Set() };
    const { client,server } = pair(t,(method,params)=>host.handle(record,method,params));
    record.peer = server; clients.add(record);
    t.after(()=>{ clients.delete(record); host.onClientClose(record); });
    return client;
  };
  const client = connect(), replica = createViewReplica();
  const initial = await client.request('session/attach',session);
  assert.equal(replica.apply(initial.view_frame).entries[0].model[0].content.length,MAX_FRAME_BYTES);
  const event = new Promise(resolve=>client.once('notification',resolve));
  view = { entries,docs:{'pi.live':{generation:{text:'next'}}} };
  publish({ ...session,session,snapshot:{messages:[]},view,event:null });
  const update = await event;
  assert.equal(update.method,'session/event');
  assert.equal(update.params.view_frame.sequence,update.params.cursor.sequence);
  assert.equal(update.params.view_frame.entries,undefined);
  assert.equal(replica.apply(update.params.view_frame).docs['pi.live'].generation.text,'next');
  client.close();
  const recovered = await connect().request('session/attach',{...session,after_cursor:initial.cursor});
  assert.deepEqual(recovered.view_frame.view,{...view,failure:null});
  assert.equal(recovered.cursor.sequence,update.params.cursor.sequence);
});
