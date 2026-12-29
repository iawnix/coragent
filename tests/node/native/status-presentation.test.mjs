import assert from 'node:assert/strict';
import test from 'node:test';
import {EventEmitter} from 'node:events';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {pinnedPiSource} from './test-environment.mjs';
import {projectMonitorContinuation} from '../../../apps/agent/tasks/projection.mjs';
import {activityStatus,contextMatches,createStatusPresentation,usageTotals} from '../../../apps/agent/terminal/status/presentation.mjs';
import {createDocumentView} from '../../../apps/agent/terminal/renderers/document.mjs';
import {createCommandPresentation} from '../../../apps/agent/terminal/commands/panel.mjs';
import {subscribeMonitor} from '../../../apps/agent/terminal/status/monitor.mjs';
import {stripVTControlCharacters} from 'node:util';
const tui = await import(pathToFileURL(join(pinnedPiSource(),'packages/tui/src/index.ts')));
const nativeTheme = await import(pathToFileURL(join(pinnedPiSource(),'packages/coding-agent/src/modes/interactive/theme/theme.ts')));
const theme = {fg:(_,text)=>text,bold:text=>text};
const agent={model:{provider:'fixture',modelId:'a'},thinkingLevel:'medium'};
const view={entries:[{id:1}],docs:{'pi.agent':agent,'pi.usage':{models:{'fixture/a':{input:10,output:20,cacheRead:30,totalTokens:60}}}}};
const telemetry={entryId:1,firstEntryId:1,model:agent.model,contextTokens:48000,contextWindow:200000,inputBudgetTokens:131072};

test('usage ledger survives compacted entries and model switch invalidates context',()=>{
 const status=createStatusPresentation({session:{workspaceId:'工作区',sessionId:'bb7a1aa2-d9c2-454e-9907-bbf519a28faf'},theme,...tui});
 status.update({view,telemetry});
 const rendered=status.footer.render(150);
 assert.equal(rendered.length,1);
 assert.match(rendered[0],/工作区 · a \(medium\).*48\.0k\/200\.0k \(24%\)/);
 assert.match(status.usageDetails(),/Total tokens: 60/);
 assert.match(status.usageDetails(),/Input budget: 131,072/);
 for(const width of [12,30,60,100,180]) for(const line of status.footer.render(width)) assert.ok(tui.visibleWidth(line)<=width,line);
 assert.equal(usageTotals(view.docs['pi.usage']).reasoning,null);
 assert.equal(usageTotals({models:{a:{input:10},b:{}}}).input,null);
 const compacted={...view,entries:[{id:10,kind:'pi.compaction'},{id:1}]};
 assert.equal(contextMatches(compacted,telemetry),false);
 status.update({view:compacted});
 assert.match(status.footer.render(150).join('\n'),/Updating\/200\.0k/);
 assert.match(status.usageDetails(),/Context: Updating \/ 200,000/);
 assert.match(status.usageDetails(),/Total tokens: 60/);
 const switched={...view,docs:{...view.docs,'pi.agent':{model:{provider:'fixture',modelId:'b'}}}};
 assert.equal(contextMatches(switched,telemetry),false);
 status.update({view:switched});
 assert.match(status.footer.render(150).join('\n'),/Updating\/Unknown/);
 assert.doesNotMatch(status.footer.render(150).join('\n'),/200\.0k|Budget/);
 assert.match(status.usageDetails(),/Context: Updating \/ —/);
});

test('context refresh errors retain only matching model capacity and recover independently of Monitor',()=>{
 const status=createStatusPresentation({session:{workspaceId:'w',sessionId:'s'},theme,...tui});
 status.update({view,telemetry,telemetryError:'Context request timed out'});
 assert.match(status.footer.render(150).join('\n'),/Unavailable\/200\.0k/);
 assert.doesNotMatch(status.footer.render(150).join('\n'),/48\.0k|24%|Budget/);
 assert.match(status.usageDetails(),/Context: Unavailable \/ 200,000/);
 assert.match(status.usageDetails(),/Context refresh: Context request timed out/);
 status.update({telemetry,telemetryError:null,monitorError:'Monitor request timed out'});
 assert.match(status.footer.render(150).join('\n'),/48\.0k\/200\.0k \(24%\)/);
 assert.doesNotMatch(status.usageDetails(),/Context refresh:/);
 status.update({view:{...view,entries:[{id:2}]}});
 assert.match(status.footer.render(150).join('\n'),/Updating\/200\.0k/);
 status.update({telemetry:{...telemetry,entryId:2,firstEntryId:2,contextTokens:50000}});
 assert.match(status.footer.render(150).join('\n'),/50\.0k\/200\.0k \(25%\)/);
 // Idle connected monitor with no task and 0 jobs stays hidden.
 status.update({monitorError:null,monitor:snapshot({task:null,jobs:{scope:'session',active:[],counts:{running:0,queued:0},active_omitted:0},execution:{state:'idle'}})});
 assert.deepEqual(status.activity.render(80),[]);
});

const task = {user_task_id:'t1',title:'Research',objective:'Compare paths',state:'active',reason:null,criteria:[{id:'c1',description:'Final report'}],wait:null,progress:null,continuation:{reservation:null},updated_at:new Date().toISOString()};
const snapshot = (changes={}) => {
 const data = {session_id:'s',workspace_id:'w',task,jobs:{scope:'task',active:[{job_id:'j1',state:'running'}],counts:{running:1,queued:0},active_omitted:0},execution:{state:'running'},task_controller:{error:null,last_checked_at:new Date().toISOString(),check_interval_ms:1000},automatic_continuation_enabled:true,updated_at:new Date().toISOString(),...changes};
 const {task_controller,automatic_continuation_enabled,...wire}=data;
 return {...wire,continuation:projectMonitorContinuation(data.task,{...task_controller,automatic_continuation_enabled})};
};

test('Monitor connection, Task lifecycle and Job counts remain independent',()=>{
 const cases = [
  [{}, 'Researching'],
  [{task:{...task,state:'completing'}}, 'Preparing delivery'],
  [{task:{...task,state:'waiting',wait:{job_ids:['j1'],mode:'all'}}}, 'Waiting for compute'],
  [{task:{...task,state:'paused'}}, 'Paused'],
  [{task:{...task,state:'blocked',reason:'Missing reference data'}}, 'Needs attention'],
  [{task:{...task,state:'cancelled'}}, 'Cancelled'],
  [{task:{...task,state:'completed'}}, 'Completed'],
  [{task:{...task,state:'partial'}}, 'Partially completed'],
  [{execution:{state:'idle'}}, 'Researching'],
  [{execution:{state:'idle'},task:{...task,continuation:{reservation:'r1'}}}, 'Researching'],
  [{execution:{state:'idle'},automatic_continuation_enabled:false}, 'Researching'],
  [{automatic_continuation_enabled:false}, 'Researching'],
  [{task:null,execution:{state:'idle'}}, 'None'],
  [{task:null}, 'None'],
  [{task_controller:{error:{code:'task_reconcile_failed'}}}, 'Researching'],
  [{task:{...task,state:'waiting'},task_controller:{error:{code:'kernel_request_timeout'}}}, 'Waiting for compute'],
  [{task_controller:{last_checked_at:null}}, 'Researching'],
  [{execution:{state:'idle'},task_controller:{last_checked_at:null}}, 'Researching'],
  [{task_controller:{last_checked_at:new Date(Date.now()-31000).toISOString(),check_interval_ms:1000}}, 'Researching'],
 ];
 for (const [changes, expected] of cases) {
  const result = activityStatus({monitor:snapshot(changes),sessionId:'s'});
  assert.equal(result.connection, 'Connected');
  assert.equal(result.taskState, expected);
  assert.equal(result.text, `Monitor: Connected · Task: ${expected} · Job: 1 running, 0 queued`);
 }
 const monitor=snapshot();
 for (const [changes, connection] of [[{monitorError:'offline'},'Disconnected'],[{now:Date.now()+31000},'Unknown'],[{sessionId:'other'},'Connecting']]) {
  const result=activityStatus({monitor,sessionId:'s',...changes});
  assert.equal(result.connection,connection);
  assert.equal(result.taskState,'Unknown');
  assert.equal(result.jobSummary,'Unknown');
  assert.equal(result.running,null);
  assert.equal(result.queued,null);
  assert.ok(result.detail);
 }
 assert.match(activityStatus({sessionId:'s',monitor:snapshot({jobs:{active:[]}})}).text,/Job: Unknown/);
});

test('blocked task details stay in Monitor while the activity line remains short and tracks recovery',()=>{
 const status=createStatusPresentation({session:{workspaceId:'w',sessionId:'s'},theme,...tui});
 const reason='输入构造失败，需要修正结构。'.repeat(40)+'\n等待进一步指令。';
 status.update({monitor:snapshot({execution:{state:'idle'},task:{...task,state:'blocked',reason}})});
 const line=status.activity.render(80).join('');
 assert.match(line,/Task: Needs attention · Job: 1 running, 0 queued/);
 assert.doesNotMatch(line,/输入构造|等待进一步/);
 assert.ok(tui.visibleWidth(line)<=80);
 assert.ok(status.monitorDetails().includes(reason));
 status.update({monitor:snapshot({task:{...task,state:'blocked',reason}})});
 assert.match(status.activity.render(80).join(''),/Task: Needs attention · Job: 1 running, 0 queued/);
 status.update({monitor:snapshot()});
 assert.match(status.activity.render(80).join(''),/Task: Researching · Job: 1 running, 0 queued/);
 assert.doesNotMatch(status.monitorDetails(),/输入构造|Task blocked|Needs attention/);
});

test('Monitor connection color is independent of a paused Task and fits the normal layout',()=>{
 const colors=[];
 const status=createStatusPresentation({session:{workspaceId:'w',sessionId:'s'},monochrome:false,theme:{fg:(color,text)=>{colors.push([color,text]);return text;}},...tui});
 status.update({monitor:snapshot({task:{...task,state:'paused'}})});
 assert.match(status.activity.render(80).join(''),/Monitor: Connected · Task: Paused · Job: 1 running, 0 queued/);
 assert.deepEqual(colors.map(([color])=>color),['muted','muted','muted']);
 for(const width of [0,1,2,8,12,20,80]) for(const line of status.activity.render(width)) assert.ok(tui.visibleWidth(line)<=width);
 assert.match(status.monitorDetails(),/The task is paused/);
 assert.match(status.monitorDetails(),/Goal: Compare paths/);
 assert.doesNotMatch(status.monitorDetails(),/control_epoch|producer|generation/);
 const plain=createStatusPresentation({session:{sessionId:'s'},monochrome:true,theme:{fg(){throw new Error('monochrome must not color activity');}},...tui});
 assert.match(plain.activity.render(80).join(''),/Monitor: Connecting · Task: Unknown · Job: Unknown/);
});

test('document pages resize without overflowing or losing their logical anchor',()=>{
 let rows=24;
 const doc=createDocumentView({title:'System prompt',body:Array.from({length:70},(_,i)=>`line-${i} 内容 `.repeat(3)).join('\n'),
 theme,monochrome:true,command:'sys-prompt',wrapText:tui.wrapTextWithAnsi,truncateToWidth:tui.truncateToWidth,visibleWidth:tui.visibleWidth,rows:()=>rows});
 const first=doc.render(80).join('\n');assert.match(first,/line-0/);
 doc.handleInput('\x1b[C');const second=doc.render(80).join('\n');assert.doesNotMatch(second,/line-0 /);
 const anchor=/line-\d+/.exec(second)[0];rows=30;
 const resized=doc.render(50);assert.ok(resized.some(line=>line.includes(anchor)));
 assert.ok(resized.length<=rows-5);
 for(const line of resized) assert.ok(tui.visibleWidth(line)<=50);
 doc.handleInput('\x1b[H');assert.match(doc.render(80).join('\n'),/line-0/);
});

test('documents clamp at the last full page and short panels never scroll',()=>{
 const make = body => createDocumentView({...tui,wrapText:tui.wrapTextWithAnsi,command:'monitor',title:'Monitor',body,mode:'panel',monochrome:true});
 const doc=make(Array.from({length:40},(_,i)=>`row ${i}`).join('\n'));
 doc.setViewport(12);
 const first=doc.render(80);
 for(let i=0;i<100;i++) { doc.handleInput('\x1b[B'); assert.equal(doc.render(80).length,first.length); }
 const end=doc.render(80);
 assert.match(end[1],/32–40\/40/);
 assert.match(end[2],/row 31/);
 assert.match(end.at(-2),/row 39/);
 doc.handleInput('\x1b[H'); doc.render(80); doc.handleInput('\x1b[F');
 assert.deepEqual(doc.render(80),end);
 for(const key of ['\x1b[B','\x1b[C','\x1b[6~',' ']) { doc.handleInput(key); assert.deepEqual(doc.render(80),end); }
 const short=make('Running: 2\nPending delivery: 1');short.setViewport(12);
 const unchanged=short.render(80);
 assert.doesNotMatch(unchanged.join('\n'),/Scroll|Page|Home\/End|\d+–\d+/);
 for(const key of ['\x1b[B','\x1b[F','\x1b[C']) { short.handleInput(key); assert.deepEqual(short.render(80),unchanged); }
});

test('live documents retain their position and reading pages fill the assigned viewport',()=>{
 let body=Array.from({length:40},(_,i)=>`row ${i}`).join('\n');
 const doc=createDocumentView({...tui,wrapText:tui.wrapTextWithAnsi,command:'monitor',title:'Monitor',body:()=>body,monochrome:true});
 doc.setViewport(12);doc.render(80);doc.handleInput('\x1b[C');
 const anchor=doc.render(80)[2];
 body=body.replace('row 39','updated');doc.invalidate();
 assert.equal(doc.render(80)[2],anchor);
 doc.setViewport(15);assert.equal(doc.render(80)[2],anchor);
 body='Only one line';doc.setViewport(20,true);
 const page=doc.render(80);
 assert.equal(page.length,20);assert.match(page[2],/Only one line/);assert.match(page.at(-1),/Esc Back/);
 assert.doesNotMatch(page.at(-1),/Scroll/);
});

test('widening a wrapped line retains the same logical line',()=>{
 const doc=createDocumentView({...tui,wrapText:tui.wrapTextWithAnsi,command:'research',title:'Research',
   body:Array.from({length:30},(_,i)=>`entry-${i} `+'detail '.repeat(12)).join('\n'),monochrome:true});
 doc.setViewport(10);doc.render(24);
 for(let i=0;i<8;i++) doc.handleInput('\x1b[B');
 doc.render(24);
 assert.match(doc.render(120)[2],/entry-1 /);
});

test('document fields use theme roles and repaint across themes without changing text or anchors',()=>{
 const body='Status: Stopped\nrevision: 18\ninput refs: []\nstate: blocked\ncontent omitted: false\n'
   + 'Input: 10 · Output: 20\n' + Array.from({length:25},(_,i)=>`entry: line-${i}`).join('\n');
 const make=monochrome=>createDocumentView({...tui,wrapText:tui.wrapTextWithAnsi,command:'research',title:'Research',
   body,theme:()=>nativeTheme.theme,monochrome});
 nativeTheme.initTheme('dark');
 const doc=make(false);doc.setViewport(12);
 const dark=doc.render(80).join('\n');
 for(const [role,value] of [['accent','revision:'],['syntaxNumber','18'],['muted','[]'],['warning','blocked'],
   ['syntaxKeyword','false'],['accent','Output:'],['warning','Stopped']]) assert.ok(dark.includes(nativeTheme.theme.fg(role,value)),value);
 nativeTheme.initTheme('light');
 const light=doc.render(80).join('\n');
 assert.notEqual(dark,light);assert.equal(stripVTControlCharacters(dark),stripVTControlCharacters(light));
 const plain=make(true);plain.setViewport(12);
 assert.equal(stripVTControlCharacters(light),plain.render(80).join('\n'));
 doc.handleInput('\x1b[C');const anchor=stripVTControlCharacters(doc.render(80)[2]);
 nativeTheme.initTheme('dark');assert.equal(stripVTControlCharacters(doc.render(80)[2]),anchor);
 for(const width of [20,32,80]) for(const line of doc.render(width)) assert.ok(tui.visibleWidth(line)<=width);
});

test('system prompt highlighting preserves Markdown source, fenced content and monochrome text',()=>{
 nativeTheme.initTheme('dark');
 const body='Working directory: /workspace\n# Role and instructions\nUse `task_read` to inspect.\n'
   + '- Preserve evidence\n```text\n# literal heading\nstate: failed\n```\nSHA256: fixture';
 const make=monochrome=>createDocumentView({...tui,wrapText:tui.wrapTextWithAnsi,command:'sys-prompt',title:'System prompt',
   body,theme:()=>nativeTheme.theme,monochrome});
 const doc=make(false);doc.setViewport(20);
 const colored=doc.render(100).join('\n');
 for(const [role,value] of [['accent','Working directory:'],['mdHeading','# Role and instructions'],
   ['mdCode','`task_read`'],['mdCodeBlock','# literal heading'],['mdCodeBlock','state: failed']]) {
   assert.ok(colored.includes(nativeTheme.theme.fg(role,value)),value);
 }
 const plain=make(true);plain.setViewport(20);
 assert.equal(stripVTControlCharacters(colored),plain.render(100).join('\n'));
 assert.equal(stripVTControlCharacters(colored).split('\n').slice(2,-1).map(line=>line.trimEnd().slice(1)).join('\n'),body);
});

test('usage and monitor details stay separate while disconnection overrides cached progress',()=>{
 const status=createStatusPresentation({session:{workspaceId:'w',sessionId:'s'},theme,...tui});
 status.update({view,telemetry,monitor:snapshot()});
 assert.match(status.usageDetails(),/Total tokens: 60/);
 assert.match(status.usageDetails(),/Reasoning: —/);
 assert.doesNotMatch(status.usageDetails(),/Monitor|Task:/);
 assert.doesNotMatch(status.monitorDetails(),/tokens|Context/);
 status.update({monitorError:'offline'});
 assert.match(status.activity.render(80).join(''),/Monitor: Disconnected · Task: Unknown · Job: Unknown/);
 assert.match(status.monitorDetails(),/Monitor is unavailable/);
 assert.doesNotMatch(status.monitorDetails(),/Working|Task: Research/);
 assert.match(status.monitorDetails(),/Connection: offline/);
 status.update({monitorError:null,monitor:snapshot({updated_at:new Date(Date.now()-31000).toISOString()})});
 assert.match(status.monitorDetails(),/Status is stale/);
 assert.doesNotMatch(status.monitorDetails(),/Working|Task: Research/);
 status.update({monitorError:null,monitor:snapshot({task:{...task,state:'completed'}})});
 assert.match(status.activity.render(80).join(''),/Completed/);
});

test('monitor subscription refreshes on reconnect and cleans up its connection',async()=>{
 const peers=[];let updates=0,errors=0;
 const connect=async()=>{const p=new EventEmitter();p.request=async(method,params)=>{assert.equal(method,'monitor/subscribe');assert.deepEqual(params,{workspace_ids:['w']});return {};};p.close=()=>{p.closed=true;p.emit('close')};peers.push(p);return p;};
 const dispose=subscribeMonitor({connect,workspaceId:'w',sessionId:'s',onChange:()=>updates++,onError:()=>errors++,retryMs:5});
 try{
 await new Promise(r=>setTimeout(r,10));assert.equal(updates,1);
 peers[0].emit('notification',{method:'monitor/change',params:{workspace_id:'other',session_id:'s'}});assert.equal(updates,1);
 peers[0].emit('notification',{method:'monitor/change',params:{workspace_id:'w',session_id:'other'}});assert.equal(updates,1);
 peers[0].emit('notification',{method:'monitor/change',params:{workspace_id:'w',session_id:'s'}});assert.equal(updates,2);
 peers[0].emit('notification',{method:'monitor/event',params:{workspace_id:'w'}});assert.equal(updates,3);
 peers[0].close();await new Promise(r=>setTimeout(r,15));assert.equal(errors,1);assert.equal(peers.length,2);assert.equal(updates,4);
 }finally{dispose();}
 assert.ok(peers.at(-1).closed);
});

test('command panels distinguish current and focus, fit small terminals, and support monochrome',()=>{
 nativeTheme.initTheme('dark');
 let rows=24, selected, cancelled=false;
 const items=Array.from({length:30},(_,i)=>({value:`id-${i}`,label:`模型 ${i}`,description:'e\u0301 中文 👩‍🔬 '+ 'long-id-'.repeat(20)}));
 for(const monochrome of [true,false]) {
  rows=24;
  const presentation=createCommandPresentation({...tui,theme:()=>nativeTheme.theme,monochrome,rows:()=>rows});
  const panel=presentation.selection({command:'model',title:'Select model',items,selectedValue:'id-0',onSelect:value=>{selected=value},onCancel:()=>{cancelled=true}});
  panel.render(80); panel.handleInput('\x1b[B'); panel.invalidate();
  let rendered=panel.render(80).join('\n');
  assert.match(rendered,/\[current\] 模型 0/); assert.match(rendered,/› 模型 1/);
  assert.equal(rendered !== stripVTControlCharacters(rendered), !monochrome);
  for(const [width,height] of [[80,24],[120,30],[32,12],[20,10]]) {
   rows=height;
   for(const component of [panel,presentation.feedback({command:'reload',kind:'error',message:'错误 '+ 'detail '.repeat(200)}),
    createDocumentView({...tui,wrapText:tui.wrapTextWithAnsi,command:'research summary',title:'Research',body:items.map(i=>i.description).join('\n'),monochrome,rows:()=>rows})]) {
    const lines=component.render(width);
    assert.ok(lines.length<=height-5,`${width}x${height}: ${lines.length}`);
    if (lines.length > 1) assert.match(lines.at(-1),/Esc/);
    else assert.doesNotMatch(lines[0], /Esc|\x1b\[48;/);
    for(const line of lines) assert.ok(tui.visibleWidth(line)<=width);
    if(monochrome) assert.doesNotMatch(lines.join('\n'),/\x1b\[/);
   }
  }
  panel.handleInput('\r'); assert.equal(selected,'id-1');
  panel.handleInput('\x1b'); assert.equal(cancelled,true);
 }
});

test('theme changes repaint open command surfaces without changing their selection',()=>{
 nativeTheme.initTheme('dark');
 const presentation=createCommandPresentation({...tui,theme:()=>nativeTheme.theme,monochrome:false});
 const panel=presentation.selection({command:'model',title:'Select model',items:[
  {value:'a',label:'Model A'},{value:'b',label:'Model B'},
 ],selectedValue:'a',onSelect(){},onCancel(){}});
 panel.handleInput('\x1b[B');
 const dark=panel.render(80).join('\n');
 nativeTheme.initTheme('light');
 const light=panel.render(80).join('\n');
 assert.notEqual(dark,light);
 assert.equal(stripVTControlCharacters(dark),stripVTControlCharacters(light));
 assert.match(stripVTControlCharacters(light),/› Model B/);
 nativeTheme.initTheme('dark');
});

test('selector clicks retain their pressed item when the viewport recenters',()=>{
 let selected;
 const panel=createCommandPresentation({...tui,monochrome:true}).selection({
  command:'model',title:'Select model',items:Array.from({length:20},(_,i)=>({value:String(i),label:`Model ${i}`})),
  selectedValue:'0',onSelect:value=>{selected=value;},onCancel(){},
 });
 panel.setViewport(12); panel.render(80);
 panel.handleMouse({type:'press',button:'left',y:8});
 panel.render(80);
 panel.handleMouse({type:'click',button:'left',y:8});
 assert.equal(selected,'3');
 panel.handleMouse({type:'wheel',wheelDelta:1});
 assert.match(panel.render(80).join('\n'),/› Model 4/);
 panel.handleMouse({type:'click',button:'left',y:0});
 assert.equal(selected,'3');
});

test('long errors expose complete details while the feedback remains bounded',()=>{
 const body='Missing task ID\nUsage: /monitor task pause <id>\n'+'A useful explanation. '.repeat(30);
 const presentation=createCommandPresentation({...tui,monochrome:true,createDocument:options=>createDocumentView({
  ...tui,wrapText:tui.wrapTextWithAnsi,monochrome:true,...options,
 })});
 const feedback=presentation.feedback({command:'monitor',kind:'error',message:body});
 assert.match(feedback.render(60)[0],/F2 Details/);
 const details=feedback.details(); details.setViewport(40); const rendered=details.render(120).join('\n');
 assert.match(rendered,/Missing task ID/); assert.match(rendered,/Usage: \/monitor task pause/);
 const plain=createStatusPresentation({session:{workspaceId:'w',sessionId:'s'},monochrome:true,theme:{fg(){throw Error('unexpected color');}},...tui});
 assert.doesNotMatch(plain.footer.render(80).join('\n'),/\x1b\[/);
});


test('execution recovery does not change Monitor connection or Task lifecycle labels', () => {
 const base = { session_id: 'recovery', updated_at: new Date().toISOString(), jobs: { counts: { running: 1, queued: 0 } },
   execution: { state: 'idle' }, automatic_continuation_enabled: true,
   task_controller: { error: null, last_checked_at: new Date().toISOString(), check_interval_ms: 30000 } };
 for (const [state,phase,label] of [['retrying','research','Researching'], ['running','delivery','Preparing delivery'],
   ['attention_required','research','Researching']]) {
   const task = { state: phase === 'delivery' ? 'completing' : 'active', execution_recovery: { state, phase } };
   const monitor = { ...base, task, continuation:projectMonitorContinuation(task,{...base.task_controller,automatic_continuation_enabled:true}) };
   const status = activityStatus({ monitor, sessionId: 'recovery' });
   assert.equal(status.connection, 'Connected');
   assert.equal(status.taskState, label); assert.doesNotMatch(status.text, /Stopped/);
   assert.equal(activityStatus({ monitor: { ...monitor, execution: { state: 'running' } }, sessionId: 'recovery' }).taskState, label);
 }
});

test('recovery requiring attention remains in details while the three status sections stay distinct', () => {
 const recovery = { state: 'attention_required', phase: 'research', reason: 'request_blocked', detail: 'Previous request exceeded context' };
 const taskWithRecovery = { ...task, execution_recovery: recovery };
 const status = createStatusPresentation({session:{workspaceId:'w',sessionId:'s'},theme,...tui});
 const running = snapshot({task:taskWithRecovery});
 status.update({monitor:running});
 assert.equal(activityStatus({monitor:running,sessionId:'s'}).connection,'Connected');
 assert.match(status.activity.render(120).join(''),/Monitor: Connected · Task: Researching · Job: 1 running, 0 queued/);
 assert.match(status.monitorDetails(),/Execution recovery needs attention/);
 assert.match(status.monitorDetails(),/Previous request exceeded context/);
 status.update({monitor:snapshot({task:taskWithRecovery,execution:{state:'idle'}})});
 assert.match(status.activity.render(120).join(''),/Monitor: Connected · Task: Researching/);
 status.update({monitor:snapshot({task})});
 assert.match(status.activity.render(120).join(''),/Task: Researching/);
 assert.doesNotMatch(status.monitorDetails(),/Previous request exceeded context/);
});
