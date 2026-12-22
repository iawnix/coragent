import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { stripVTControlCharacters } from 'node:util';
import test from 'node:test';
import { createClientTui } from '../../../apps/agent/terminal/tui.mjs';
import { createTerminalSession } from '../../../apps/agent/terminal/session.mjs';
import { createDocumentView } from '../../../apps/agent/terminal/renderers/document.mjs';
import { loadPi } from '../../../apps/agent/runtime/source.mjs';
import { pinnedPiSource } from './test-environment.mjs';

const sourceRoot = pinnedPiSource();
const { VirtualTerminal } = await import(pathToFileURL(join(sourceRoot, 'packages/tui/test/virtual-terminal.ts')).href);
const { renderLayoutFrame } = await import(pathToFileURL(join(sourceRoot, 'packages/tui/src/layout.ts')).href);
const components = await loadPi('tui', sourceRoot);
const tick = () => new Promise(resolve => setImmediate(resolve));
async function until(check) {
  for (let i = 0; i < 200; i++) { if (check()) return; await new Promise(resolve => setTimeout(resolve, 10)); }
  assert.fail('terminal action did not finish');
}
async function fixture(t, input) {
  const terminal = new VirtualTerminal(100, 28), lifetime = new AbortController(), calls = [];
  let quits = 0;
  const request = async (method, params) => {
    calls.push({ method, params });
    if (input && method.startsWith('input/')) return input(method);
    if (method === 'input/send') return { accepted: true };
    if (method === 'session/pause') return { accepted: true };
    if (method === 'session/compact') return { task_id: '1' };
    if (method === 'session/query' && params.query === 'compaction') return { status: 'running' };
    if (method === 'models/list') return { models: Array.from({length:30}, (_, i) => ({provider:'fixture',id:`model-${i}`,name:`Model ${i}`})), selected: {provider:'fixture',id:'model-0'} };
    throw new Error('fixture query failed');
  };
  const session = createTerminalSession({ request, workspaceId:'w', sessionId:'s', signal:lifetime.signal,
    quit() { quits++; }, switchSession() { assert.fail('unexpected switch'); } });
  session.monitor = async () => ({ workspace_id:'w',session_id:'s',task:null,jobs:{scope:'session',active:[],counts:{running:0,queued:0,total:0},active_omitted:0},execution:{state:'idle'},continuation:{state:'idle'} });
  session.subscribeMonitor = () => () => {};
  const peer = Object.assign(new EventEmitter(), {
    async request() { return { cursor:{epoch:'fixture',sequence:0}, view_frame:{ sequence:0, view:{entries:[{id:1,kind:'pi.user',model:[{role:'user',content:'Conversation retained'}]}],docs:{}} } }; },
    close() {},
  });
  const client = await createClientTui({ session,request,connect:async()=>peer,sourceRoot,terminal });
  t.after(() => { client.close(); lifetime.abort(); terminal.dispose?.(); });
  client.start(); await tick();
  const text = () => stripVTControlCharacters(renderLayoutFrame(client.layoutRoot, 100, 28, () => {}).lines.join('\n'));
  const render = async () => { client.tui.renderNow(); await terminal.flush(); text(); };
  await render();
  const submit = value => { terminal.sendInput(`\x1b[200~${value}\x1b[201~`); terminal.sendInput('\r'); };
  return { terminal, client, calls, text, render, submit, quits:()=>quits };
}

test('submitting paths and multiline pasted text preserves ordinary input', async t => {
  const f = await fixture(t);
  for (const value of ['/home/fixture/input.xyz', '/input.xyz', '/research read\nthis is a pasted message']) {
    f.submit(value);
    await until(() => f.calls.some(row => row.method === 'input/send' && row.params.text === value));
  }
});

test('failed facet command restores the exact editable draft', async t => {
  const f = await fixture(t);
  f.submit('/research read node_123');
  await until(() => f.client.editor.getText() === '/research read node_123');
});

test('Escape pauses durable work while compact is still pending', async t => {
  const f = await fixture(t); f.submit('/compact');
  await until(() => f.calls.some(row => row.method === 'session/compact'));
  f.terminal.sendInput('\x1b');
  await until(() => f.calls.some(row => row.method === 'session/pause'));
  assert.equal(f.calls.filter(row => row.method === 'session/pause').length, 1);
});

test('Kitty release never repeats clear, quit or panel dismissal', async t => {
  const f = await fixture(t); f.client.editor.setText('draft');
  f.terminal.sendInput('\x1b[99;5:1u'); f.terminal.sendInput('\x1b[99;5:3u');
  await tick(); assert.equal(f.client.editor.getText(), ''); assert.equal(f.quits(), 0);
  f.submit('/model'); await until(() => f.text().includes('Select model'));
  f.terminal.sendInput('\x1b[27;1:1u'); f.terminal.sendInput('\x1b[27;1:3u'); await tick();
  assert.equal(f.calls.filter(row => row.method === 'session/pause').length, 0);
});

test('real dispatcher gives selector and document their page keys; compact panels retain chat', async t => {
  const f = await fixture(t); f.submit('/model'); await until(() => f.text().includes('Select model')); await f.render();
  assert.match(f.text(), /Conversation retained/);
  f.terminal.sendInput('\x1b[6~'); await f.render();
  assert.doesNotMatch(f.text(), /Session · 1\/30/);
  f.terminal.sendInput('\x1b'); await tick();
  const document = createDocumentView({ ...components, wrapText:components.wrapTextWithAnsi, title:'Long document', command:'fixture', mode:'page', body:Array.from({length:90},(_,i)=>`line-${String(i).padStart(3,'0')}`).join('\n') });
  void f.client.ui.showDocument(document); await f.render(); assert.match(f.text(), /line-000/);
  f.terminal.sendInput('\x1b[6~'); await f.render(); assert.doesNotMatch(f.text(), /line-000/);
  f.terminal.sendInput('\x1b[5~'); await f.render(); assert.match(f.text(), /line-000/);
});

test('resubmitting the restored draft keeps its identity after a timeout and an early negative status', async t => {
  let sends = 0;
  const f = await fixture(t, method => {
    if (method === 'input/status') return { accepted: false, state: 'not_found' };
    if (++sends === 1) throw Object.assign(new Error('still in flight'), { code: 'request_timeout' });
    return { accepted: true };
  });
  f.submit('same draft');
  await until(() => f.client.editor.getText() === 'same draft');
  f.terminal.sendInput('\r');
  await until(() => sends === 2);
  const [first, retry] = f.calls.filter(row => row.method === 'input/send');
  assert.deepEqual(retry.params, first.params);
});
