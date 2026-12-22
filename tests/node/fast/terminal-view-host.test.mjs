import test from 'node:test';
import assert from 'node:assert/strict';
import { createHostSessions } from '../../../apps/agent/host/sessions.mjs';
import { createViewReplica } from '../../../apps/agent/transport/view-stream.mjs';

test('all clients share view deltas, snapshot and one epoch cursor',async()=>{
  let publish,reads=0;
  const session={workspace_id:'w',session_id:'s'},entries=[{id:1,kind:'pi.user',model:[{role:'user',content:'hello'}]}];
  const initial={conversation:{id:1},entries,docs:{}};
  const snapshot={messages:[{role:'user',content:'hello'}],is_streaming:false};
  const makeClient=()=>{const events=[];return {events,subscriptions:new Set(),peer:{notify:(method,params)=>events.push({method,params}),close:assert.fail}};};
  const terminal=makeClient(),phone=makeClient();
  const backend={setEventHandler(handler){publish=handler;},readSession:async()=>{reads++;return {session,snapshot,view:initial};}};
  const host=createHostSessions({sessionBackend:backend,clients:new Set([terminal,phone]),workspace:async()=>{},epoch:'fixture'});
  const response=await host.handle(terminal,'session/attach',{workspace_id:'w',session_id:'s'});
  await host.handle(phone,'session/attach',{workspace_id:'w',session_id:'s'});
  const replica=createViewReplica(); replica.apply(response.view_frame);
  const live={conversation:{id:1},entries,docs:{'pi.live':{run:{taskId:1},generation:{message:{content:[{type:'text',text:'delta'}]}}}}};
  publish({...session,session,snapshot,view:live,event:null});
  assert.equal(reads,2); assert.equal(terminal.events.length,1); assert.equal(terminal.events[0].method,'session/event');
  assert.equal(terminal.events[0].params.view_frame.entries,undefined);
  assert.deepEqual(replica.apply(terminal.events[0].params.view_frame),{...live,failure:null});
  assert.deepEqual(terminal.events,phone.events); assert.equal(terminal.events[0].params.view_frame.sequence,terminal.events[0].params.cursor.sequence); assert.equal(phone.events[0].method,'session/event'); assert.deepEqual(phone.events[0].params.snapshot.messages,snapshot.messages);
  publish({...session,session,snapshot,view:live,event:null}); assert.equal(terminal.events.length,2);
  replica.apply(terminal.events.at(-1).params.view_frame);
  const failure={summary:'Blocked',detail:'fixture'};
  publish({...session,session,snapshot:{...snapshot,runtime_error:failure},view:live,event:null});
  assert.deepEqual(replica.apply(terminal.events.at(-1).params.view_frame).failure,failure);
  await host.handle(terminal,'session/detach',{workspace_id:'w',session_id:'s'});
  publish({...session,session,snapshot,view:initial,event:null}); assert.equal(terminal.events.length,3);
  await assert.rejects(host.handle(terminal,'session/attach',{workspace_id:'w',session_id:'s',view_stream:true}),{code:'invalid_input'});
});

test('monitor-only sessions publish streaming changes without constructing a transcript', () => {
  const states = [];
  let publish;
  createHostSessions({ sessionBackend: {setEventHandler(handler) { publish = handler; }},
    clients: new Set(), epoch: 'fixture', onMonitorChange: (_, detail) => states.push(detail.state) });
  for (const is_streaming of [false, true, true, false]) {
    publish({ workspace_id: 'w', session_id: 's', session: {is_streaming},
      getSnapshot: () => assert.fail('monitor hints should only read the summary') });
  }
  assert.deepEqual(states, ['idle', 'running', 'idle']);
});
