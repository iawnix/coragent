import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, writeFile, readFile, rm, chmod } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createServer } from 'node:http';
import { verifyPlugin } from '../../apps/agent/resources/plugins.mjs';
import { loadPluginRuntime, capabilityName } from '../../apps/agent/plugins/runtime.mjs';
import { bindRuntimeSurface, readRuntimeSurface } from '../../apps/agent/plugins/session.mjs';
import { attachToolErrorEnvelope, wrapToolForHarness } from '../../apps/agent/tools/envelope.mjs';
import { createToolExecutionContext } from '../../apps/agent/tools/context.mjs';

async function fixture(t, capabilities, files, name = 'example.extension') {
  const root = await mkdtemp(join(tmpdir(), 'extension-runtime-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const manifest = { $schema: 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json',
    name, version: '1.0.0', extensions: { 'org.coragent': capabilities } };
  const inventory = {};
  for (const [name, content] of Object.entries({ ...files, 'plugin.json': JSON.stringify(manifest) })) {
    await writeFile(join(root, name), content);
    inventory[name] = 'sha256:' + createHash('sha256').update(content).digest('hex');
  }
  await writeFile(join(root, 'resources.json'), JSON.stringify({ schema_version: 'coragent-resources/1', files: inventory }));
  const plugin = await verifyPlugin(root);
  const data = await mkdtemp(join(tmpdir(), 'extension-data-'));
  t.after(() => rm(data, { recursive: true, force: true }));
  return { plugin, data, root };
}

test('Durable factory resolves resources and releases all contributions even if one disposer fails', async t => {
  const { plugin, data, root } = await fixture(t, { durable: ['first.mjs', 'second.mjs'] }, {
    'data.txt': 'owned resource',
    'first.mjs': `import { writeFile } from 'node:fs/promises';
      export default host => ({ tools: [{name:'read', description:'Read resource',parameters:{type:'object',properties:{}},
      metadata:{effect:'read'},execute:async()=>({content:[{type:'text',text:host.resource('data.txt')}]})}],
      dispose:()=>writeFile(host.workspaceRoot+'/disposed','yes') });`,
    'second.mjs': `export default () => ({dispose:()=>{throw new Error('fixture failure')}});`,
  });
  const runtime = await loadPluginRuntime([plugin], { workspaceRoot: data, dataRoot: data });
  assert.deepEqual(runtime.diagnostics, []);
  assert.equal(runtime.extensions.length, 2);
  assert.equal((await runtime.tools[0].execute({})).content[0].text, join(root, 'data.txt'));
  await assert.rejects(runtime.cleanup(), /cleanup failed/);
  assert.equal(await readFile(join(data, 'disposed'), 'utf8'), 'yes');
  await runtime.cleanup();
});

const server = `import { createInterface } from 'node:readline';
const lines=createInterface({input:process.stdin});
for await (const line of lines) {
 const r=JSON.parse(line); if(r.id===undefined) continue;
 let result;
 if(r.method==='initialize') result={protocolVersion:r.params.protocolVersion,capabilities:{tools:{}},serverInfo:{name:'fixture',version:'1'}};
 if(r.method==='tools/list') result={tools:[{name:'inspect',description:'Inspect local fixture',inputSchema:{type:'object',properties:{wait:{type:'boolean'}}}}]};
 if(r.method==='tools/call') {if(r.params.arguments.wait) continue; result={content:[{type:'text',text:'fixture response'}],structuredContent:{pid:process.pid,inherited:process.env.FIXTURE_MCP_SECRET!==undefined}};}
 process.stdout.write(JSON.stringify({jsonrpc:'2.0',id:r.id,result})+'\\n');
}`;

test('real MCP stdio transport discovers, calls, cancels and closes its process', async t => {
  const previous = process.env.FIXTURE_MCP_SECRET;
  process.env.FIXTURE_MCP_SECRET = 'fake-parent-only-secret';
  t.after(() => { if (previous === undefined) delete process.env.FIXTURE_MCP_SECRET; else process.env.FIXTURE_MCP_SECRET = previous; });
  const { plugin, data } = await fixture(t, { mcp_policy: { fixture: { inspect: 'read' } } }, {
    'server.mjs': server,
    'mcp.json': JSON.stringify({ $schema: 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',
      mcpServers: { fixture: { type: 'stdio', command: process.execPath, args: ['${PLUGIN_ROOT}/server.mjs'] } } }),
  });
  const runtime = await loadPluginRuntime([plugin], { workspaceRoot: data, dataRoot: data });
  t.after(() => runtime.cleanup());
  assert.deepEqual(runtime.diagnostics, []);
  assert.equal(runtime.tools.length, 1);
  const tool = runtime.tools[0];
  assert.equal(tool.metadata.effect, 'read');
  const result = await tool.execute({}, {}, {});
  assert.equal(result.content[0].text, 'fixture response');
  const pid = result.details.result.pid;
  assert.equal(result.details.result.inherited, false);
  const controller = new AbortController();
  const pending = tool.execute({ wait: true }, {}, { abortSignal: controller.signal });
  controller.abort();
  await assert.rejects(pending);
  await runtime.cleanup();
  assert.throws(() => process.kill(pid, 0), { code: 'ESRCH' });
});

test('capability names distinguish punctuation and remain within model tool limits', () => {
  assert.notEqual(capabilityName('a.b', 'tool', 'inspect'), capabilityName('a-b', 'tool', 'inspect'));
  assert.match(capabilityName('a'.repeat(64), 'tool', 'b'.repeat(64)), /^[a-zA-Z0-9_]{1,64}$/);
});

test('MCP HTTP uses installation configuration headers and defaults to external write', async t => {
  let authenticated = false;
  let expectedToken = 'fake-fixture-token';
  const server = createServer(async (request, response) => {
    if (request.method !== 'POST') { response.writeHead(405).end(); return; }
    let raw = '';
    for await (const chunk of request) raw += chunk;
    const message = JSON.parse(raw);
    if (message.id === undefined) { response.writeHead(202).end(); return; }
    let result;
    if (message.method === 'initialize') result = { protocolVersion: message.params.protocolVersion,
      capabilities: { tools: {} }, serverInfo: { name: 'http-fixture', version: '1' } };
    if (message.method === 'tools/list') result = { tools: [{ name: 'Inspect', inputSchema: { type: 'object', properties: {} } }] };
    if (message.method === 'tools/call') {
      authenticated = request.headers.authorization === `Bearer ${expectedToken}`;
      result = { content: [{ type: 'text', text: 'local HTTP fixture' }] };
    }
    response.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ jsonrpc: '2.0', id: message.id, result }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  const { plugin, data } = await fixture(t, {
    config_sections: { connection: { validator: 'validate.py', validator_function: 'parse', generated_filename: 'connection.toml' } },
    mcp_config: { fixture: 'connection' },
  }, {
    'validate.py': 'def parse(value):\n    return value\n',
    'mcp.json': JSON.stringify({ $schema: 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',
      mcpServers: { fixture: { type: 'streamable-http', url: `http://127.0.0.1:${server.address().port}/mcp` } } }),
  });
  await mkdir(join(data, plugin.id));
  const config = join(data, plugin.id, 'connection.toml');
  await writeFile(config, '[headers]\nAuthorization="Bearer fake-fixture-token"\n', { mode: 0o600 });
  const runtime = await loadPluginRuntime([plugin], { workspaceRoot: data, dataRoot: data, configRoot: data });
  t.after(() => runtime.cleanup());
  assert.deepEqual(runtime.diagnostics, []);
  assert.equal(runtime.tools[0].metadata.effect, 'external_write');
  assert.match(runtime.tools[0].name, /^[a-z][a-z0-9_]*$/);
  assert.equal((await runtime.tools[0].execute({}, {}, {})).content[0].text, 'local HTTP fixture');
  assert.equal(authenticated, true);
  await bindRuntimeSurface(data, plugin.digest, runtime);
  await runtime.cleanup();
  expectedToken = 'rotated-fixture-token'; authenticated = false;
  await writeFile(config, '[headers]\nAuthorization="Bearer rotated-fixture-token"\n');
  const rotated = await loadPluginRuntime([plugin], { workspaceRoot: data, dataRoot: data, configRoot: data });
  t.after(() => rotated.cleanup());
  await bindRuntimeSurface(data, plugin.digest, rotated);
  await rotated.tools[0].execute({}, {}, {});
  assert.equal(authenticated, true);
  const binding = await readFile(join(data, 'extension-capabilities.json'), 'utf8');
  assert.equal(binding.includes('fixture-token'), false);
});

test('official email check resolves a configured credential variable without sending', async t => {
  const root = await mkdtemp(join(tmpdir(), 'email-runtime-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(join(root, 'email'));
  const config = join(root, 'email/smtp.toml');
  await writeFile(config, 'provider="smtp"\npreset="custom"\nhost="localhost.invalid"\nusername="sender@example.invalid"\nrecipient="reader@example.invalid"\npassword_env="fixture_smtp_password"\n');
  await chmod(config, 0o600);
  const previous = process.env.fixture_smtp_password;
  process.env.fixture_smtp_password = 'deterministic-fake-password';
  t.after(() => { if (previous === undefined) delete process.env.fixture_smtp_password; else process.env.fixture_smtp_password = previous; });
  const plugin = await verifyPlugin(resolve('packs/email'));
  const runtime = await loadPluginRuntime([plugin], { configRoot: root, workspaceRoot: root });
  t.after(() => runtime.cleanup());
  const tool = runtime.tools.find(item => item.name === capabilityName('email', 'process', 'check'));
  const result = await tool.execute({}, { coragent: { workspace_root: root, session_id: 'fixture', operation_id: 'fixture' } }, {});
  assert.equal(result.details.result.recipient, 'reader@example.invalid');
  assert.equal(JSON.stringify(result).includes('deterministic-fake-password'), false);
});

test('invalid factory releases its disposer and partial tools; dependants fail while independent plugins start', async t => {
  const bad = await fixture(t, { durable: ['bad.mjs'], tools:[{name:'partial',description:'Partial',effect:'read',
    parameters:{type:'object',properties:{}},command:['{python}','{plugin}/stub.py']}] }, {
    'stub.py':'print("unused")',
    'bad.mjs':`import {writeFile} from 'node:fs/promises';
      export default host => ({invalid:true,dispose:()=>writeFile(host.workspaceRoot+'/disposed','yes')});`,
  }, 'broken');
  const dependent = await fixture(t, {requires:{broken:'*'}}, {}, 'dependent');
  const healthy = await fixture(t, {durable:['good.mjs']}, {
    'good.mjs':`export default () => ({tools:[{name:'inspect',description:'Inspect',parameters:{type:'object',properties:{}},
      metadata:{effect:'read'},execute:async()=>({content:[{type:'text',text:'healthy'}]})}]});`,
  }, 'healthy');
  const runtime = await loadPluginRuntime([bad.plugin,dependent.plugin,healthy.plugin], {workspaceRoot:bad.data,dataRoot:bad.data});
  t.after(() => runtime.cleanup());
  assert.deepEqual(runtime.diagnostics.map(item=>item.id), ['broken','dependent']);
  assert.equal(await readFile(join(bad.data,'disposed'),'utf8'), 'yes');
  assert.equal(runtime.tools.length,1);
  assert.equal((await runtime.tools[0].execute({})).content[0].text,'healthy');
});

for (const action of ['disconnect','shutdown']) {
  test(`MCP ${action} settles a pending external write without replay`, async t => {
    const {plugin,data} = await fixture(t, {}, {
      'server.mjs':server.replace("if(r.params.arguments.wait) continue;", `if(r.params.arguments.wait) {
        const {appendFileSync}=await import('node:fs'); appendFileSync(process.env.PLUGIN_DATA+'/calls','once\\n');
        ${action === 'disconnect' ? 'process.exit(0);' : 'continue;'} }`),
      'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{
        type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}}),
    });
    const runtime = await loadPluginRuntime([plugin],{workspaceRoot:data,dataRoot:data});
    t.after(()=>runtime.cleanup());
    assert.deepEqual(runtime.diagnostics,[]);
    const tool=runtime.tools[0];
    const pid=(await tool.execute({}, {}, {})).details.result.pid;
    const pending=assert.rejects(tool.execute({wait:true},{},{}), error =>
      error.action_outcome==='unknown' && error.retry_safe===false && error.failure_class==='ambiguous');
    const calls=join(data,plugin.id,'calls');
    for(let i=0;i<200;i++) {
      if(await readFile(calls,'utf8').catch(()=>null)) break;
      await new Promise(resolve=>setTimeout(resolve,10));
    }
    if(action==='shutdown') await runtime.cleanup();
    await pending;
    await runtime.cleanup();
    assert.equal(await readFile(calls,'utf8'),'once\n');
    assert.throws(()=>process.kill(pid,0),{code:'ESRCH'});
  });
}

test('source-only tools example loads process, Durable and MCP capabilities together', async t => {
  const data=await mkdtemp(join(tmpdir(),'example-tools-'));
  t.after(()=>rm(data,{recursive:true,force:true}));
  const plugin=await verifyPlugin(resolve('examples/plugins/tools'));
  const runtime=await loadPluginRuntime([plugin],{workspaceRoot:data,dataRoot:data});
  t.after(()=>runtime.cleanup());
  assert.deepEqual(runtime.diagnostics,[]);
  assert.equal(runtime.tools.length,4);
  const echo=runtime.tools.find(tool=>tool.name===capabilityName(plugin.id,'local','echo'));
  assert.equal((await echo.execute({text:'local fixture'},{},{})).content[0].text,'local fixture');
  const version=runtime.tools.find(tool=>tool.name===capabilityName(plugin.id,'tool','version'));
  assert.equal((await version.execute({})).content[0].text,'1.0.0');
});

test('a nested Core error retains child evidence and the outer plugin outcome', async t => {
  const { plugin, data } = await fixture(t, { durable: ['extension.mjs'] }, {
    'extension.mjs': `export default () => ({tools:[{name:'publish',description:'Publish evidence',
      parameters:{type:'object',properties:{}},metadata:{effect:'external_write'},
      execute:async(_params,api)=>api.coragent.core.call('research_result',{}, {key:'result'})}]});`,
  });
  const child = attachToolErrorEnvelope(Object.assign(new Error('Stale evidence'), { code: 'research_revision_conflict' }), 'research_result', 'child-call');
  const receipt = { command: 'research_result', call_id: 'child-call', envelope: child.toolEnvelope };
  let closed = false;
  const runtime = await loadPluginRuntime([plugin], { workspaceRoot: data,
    createCoreServices: () => ({ service: { call: async () => { throw child; } },
      receipts: () => [receipt], close: async () => { closed = true; } }),
  });
  t.after(() => runtime.cleanup());
  const trusted = createToolExecutionContext({ workspace_root: data, session_id: 'fixture',
    allowed_authorities: ['external_side_effect'], allowed_effects: ['external_write'] });
  const tool = wrapToolForHarness(runtime.tools[0], { toolContext: trusted });
  const response = await tool.execute({}, { taskId: 'parent', callId: 'outer-call' }, {});
  assert.equal(response.isError, true);
  assert.equal(closed, true);
  assert.equal(response.details.envelope.tool, runtime.tools[0].name);
  assert.equal(response.details.envelope.tool_call_id, 'outer-call');
  assert.equal(response.details.envelope.error.action_outcome, 'unknown');
  assert.deepEqual(response.details.envelope.error.details.core_calls, [receipt]);
  assert.equal(response.details.envelope.error.details.core_error.tool, 'research_result');
  assert.equal(child.toolEnvelope.tool, 'research_result');
  assert.equal(child.failure_class, undefined, 'outer classification must not mutate a cached child error');
});

test('MCP partial startup failure retains healthy services and local contributions', async t => {
  const {plugin,data}=await fixture(t, {durable:['extension.mjs']}, {
    'extension.mjs':`import {writeFile} from 'node:fs/promises';
      export default host=>({dispose:()=>writeFile(host.workspaceRoot+'/disposed','yes')});`,
    'server.mjs':`import {writeFileSync} from 'node:fs'; writeFileSync(process.env.PLUGIN_DATA+'/pid',String(process.pid));\n`+server,
    'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{
      first:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']},
      second:{type:'stdio',command:'/nonexistent-fixture-mcp-server',args:[]},
    }}),
  });
  const runtime=await loadPluginRuntime([plugin],{workspaceRoot:data,dataRoot:data});
  t.after(()=>runtime.cleanup());
  assert.deepEqual(runtime.diagnostics.map(item=>item.id),[plugin.id]);
  assert.equal(runtime.tools.length,1); assert.equal(runtime.extensions.length,1);
  await assert.rejects(readFile(join(data,'disposed')), {code:'ENOENT'});
  assert.equal(runtime.diagnostics[0].state,'service_unavailable');
  const pid=Number(await readFile(join(data,plugin.id,'pid'),'utf8'));
  process.kill(pid,0);
  await runtime.cleanup();
  assert.equal(await readFile(join(data,'disposed'),'utf8'),'yes');
  assert.throws(()=>process.kill(pid,0),{code:'ESRCH'});
});

test('configured MCP wait timeout preserves uncertain write semantics', async t => {
  const previous = process.env.CORAGENT_MCP_CALL_TIMEOUT_MS;
  process.env.CORAGENT_MCP_CALL_TIMEOUT_MS = '20';
  t.after(() => {
    if (previous === undefined) delete process.env.CORAGENT_MCP_CALL_TIMEOUT_MS;
    else process.env.CORAGENT_MCP_CALL_TIMEOUT_MS = previous;
  });
  const { plugin, data } = await fixture(t, {}, {
    'server.mjs': server,
    'mcp.json': JSON.stringify({ $schema: 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',
      mcpServers: { fixture: { type: 'stdio', command: process.execPath, args: ['${PLUGIN_ROOT}/server.mjs'] } } }),
  });
  const runtime = await loadPluginRuntime([plugin], { workspaceRoot: data, dataRoot: data });
  t.after(() => runtime.cleanup());
  assert.deepEqual(runtime.diagnostics, []);
  await assert.rejects(runtime.tools[0].execute({ wait: true }, {}, {}), error =>
    error.action_outcome === 'unknown' && error.retry_safe === false && error.failure_class === 'ambiguous');
});

for (const legacy of [false, true]) test(`offline recovery retains the bound tools and reconnects (${legacy ? 'v1' : 'v2'})`, async t => {
  const savedDelay = process.env.CORAGENT_MCP_RECONNECT_DELAY_MS;
  process.env.CORAGENT_MCP_RECONNECT_DELAY_MS = '0';
  t.after(() => { if (savedDelay === undefined) delete process.env.CORAGENT_MCP_RECONNECT_DELAY_MS; else process.env.CORAGENT_MCP_RECONNECT_DELAY_MS = savedDelay; });
  const {plugin,data} = await fixture(t, {durable:['local.mjs'],mcp_policy:{fixture:{inspect:'read'}}}, {
    'local.mjs': `export default ()=>({tools:[{name:'local',description:'Local tool',parameters:{type:'object',properties:{}},metadata:{effect:'read'},execute:async()=>({content:[{type:'text',text:'local'}]})}]});`,
    'server.mjs': `import {existsSync} from 'node:fs'; if(existsSync(process.env.PLUGIN_DATA+'/offline')) process.exit(1);\n` + server.replace("description:'Inspect local fixture'", "description:existsSync(process.env.PLUGIN_DATA+'/changed')?'Changed':'Inspect local fixture'"),
    'mcp.json': JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}}),
  });
  const options = {workspaceRoot:data,dataRoot:data};
  const online = await loadPluginRuntime([plugin], options);
  await bindRuntimeSurface(data,plugin.digest,online);
  await online.cleanup();
  if (legacy) {
    const record = await readRuntimeSurface(data,plugin.digest);
    delete record.digest; delete record.mcp_contracts;
    record.schema_version='coragent-session-capabilities/1'; record.unavailable=[];
    const canonical = value=>JSON.stringify(value,(_k,v)=>v && typeof v==='object' && !Array.isArray(v)?Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])):v);
    record.digest='sha256:'+createHash('sha256').update(canonical(record)).digest('hex');
    await writeFile(join(data,'extension-capabilities.json'),JSON.stringify(record),{mode:0o600});
  }
  const original = await readFile(join(data,'extension-capabilities.json'),'utf8');
  const recordedSurface = await readRuntimeSurface(data,plugin.digest);
  const offline = join(data,plugin.id,'offline');
  await writeFile(offline,'yes');
  const recovered = await loadPluginRuntime([plugin],{...options,recordedSurface});
  t.after(()=>recovered.cleanup());
  await bindRuntimeSurface(data,plugin.digest,recovered);
  assert.equal(await readFile(join(data,'extension-capabilities.json'),'utf8'),original);
  assert.equal((await recovered.tools.find(t=>t.description==='Local tool').execute({})).content[0].text,'local');
  const remote = recovered.tools.find(t=>t.description==='Inspect local fixture');
  await assert.rejects(remote.execute({}, {}, {}),{code:'service_unavailable',action_outcome:'not_executed',retry_safe:true});
  await rm(offline);
  assert.equal((await remote.execute({}, {}, {})).content[0].text,'fixture response');
  await recovered.cleanup();
  await writeFile(join(data,plugin.id,'changed'),'yes');
  const changed = await loadPluginRuntime([plugin],{...options,recordedSurface});
  t.after(()=>changed.cleanup());
  await bindRuntimeSurface(data,plugin.digest,changed);
  await assert.rejects(changed.tools.find(t=>t.description==='Inspect local fixture').execute({}, {}, {}),{code:'plugin_mcp_contract_changed',action_outcome:'not_executed',retry_safe:false});
});

test('offline initial binding does not grow when the service becomes available', async t => {
  const {plugin,data} = await fixture(t,{}, {'server.mjs':server,
    'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}})});
  // Empty contract represents a service unavailable during the first discovery.
  const recordedSurface={schema_version:'coragent-session-capabilities/2',mcp_contracts:{[plugin.id+'/fixture']:[]}};
  const restored=await loadPluginRuntime([plugin],{workspaceRoot:data,dataRoot:data,recordedSurface});
  t.after(()=>restored.cleanup());
  assert.equal(restored.tools.length,0);
  assert.equal(restored.diagnostics.find(item=>item.server==='fixture')?.state,'unbound');
  const fresh=await loadPluginRuntime([plugin],{workspaceRoot:data,dataRoot:data});
  t.after(()=>fresh.cleanup());
  assert.equal(fresh.tools.length,1);
});

test('MCP tool isError does not disconnect a healthy server or degrade health', async t => {
  const errServer = `import { createInterface } from 'node:readline';
    let calls = 0;
    createInterface({ input: process.stdin }).on('line', line => {
      const m = JSON.parse(line);
      if (m.method === 'initialize') process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: m.id, result: { protocolVersion: '2025-03-26', capabilities: { tools: {} }, serverInfo: { name: 'err', version: '1' } } }) + '\\n');
      else if (m.method === 'tools/list') process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: m.id, result: { tools: [{ name: 'ping', description: 'Ping fixture', inputSchema: { type: 'object', properties: { fail: { type: 'boolean' } } } }] } }) + '\\n');
      else if (m.method === 'tools/call') {
        calls++;
        const isError = Boolean(m.params?.arguments?.fail);
        process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: m.id, result: { isError, content: [{ type: 'text', text: isError ? 'bad input' : String(process.pid) + ':' + calls }] } }) + '\\n');
      }
    });`;
  const {plugin,data} = await fixture(t,{mcp_policy:{fixture:{ping:'read'}}}, {'server.mjs':errServer,
    'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}})});
  const runtime = await loadPluginRuntime([plugin], {workspaceRoot:data,dataRoot:data});
  t.after(()=>runtime.cleanup());
  const first = await runtime.tools[0].execute({fail:false},{},{});
  await assert.rejects(runtime.tools[0].execute({fail:true},{},{}), /MCP tool reported a failure/);
  assert.equal(runtime.diagnostics.length, 0);
  const second = await runtime.tools[0].execute({fail:false},{},{});
  assert.equal(first.content[0].text.split(':')[0], second.content[0].text.split(':')[0]);
  assert.equal(second.content[0].text.split(':')[1], '3');
});

test('MCP connect timeout emits no unhandledRejection and isolates the server', async t => {
  const savedTimeout = process.env.CORAGENT_MCP_CONNECT_TIMEOUT_MS;
  const unhandled = [];
  const onUnhandled = err => unhandled.push(err);
  process.on('unhandledRejection', onUnhandled);
  t.after(()=>{
    process.off('unhandledRejection', onUnhandled);
    if (savedTimeout === undefined) delete process.env.CORAGENT_MCP_CONNECT_TIMEOUT_MS; else process.env.CORAGENT_MCP_CONNECT_TIMEOUT_MS = savedTimeout;
  });
  process.env.CORAGENT_MCP_CONNECT_TIMEOUT_MS = '80';
  const silentServer = 'setInterval(() => {}, 10000);';
  const {plugin,data} = await fixture(t,{}, {'server.mjs':silentServer,
    'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}})});
  const runtime = await loadPluginRuntime([plugin], {workspaceRoot:data,dataRoot:data});
  t.after(()=>runtime.cleanup());
  await new Promise(resolve => setTimeout(resolve, 150));
  assert.equal(unhandled.length, 0);
  assert.equal(runtime.diagnostics[0]?.state, 'service_unavailable');
});

test('v1 legacy recovery does not resurrect failed non-MCP local tools as MCP stubs', async t => {
  const {plugin,data} = await fixture(t,{}, {'server.mjs':server,
    'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}})});
  const recordedSurface = {
    schema_version: 'coragent-session-capabilities/1',
    tools: [
      {name: capabilityName('other-failed', 'process', 'run'), description: 'Other tool', parameters: {type:'object',properties:{}}, metadata: {authority:'external_side_effect',effect:'read',replay:'safe',phase:'orient'}},
    ],
  };
  const restored = await loadPluginRuntime([plugin], {workspaceRoot:data,dataRoot:data,recordedSurface});
  t.after(()=>restored.cleanup());
  assert.equal(restored.tools.length, 0);
});

test('process, Durable and MCP results over 1 MiB share lossless bounded artifact references', async t => {
  const value='x'.repeat(1200000), stored=[];
  const {plugin,data}=await fixture(t,{durable:['local.mjs'],tools:[{name:'process',description:'Large process',parameters:{type:'object',properties:{}},effect:'read',command:[process.execPath,'{plugin}/process.mjs']}]}, {
    'local.mjs': `export default ()=>({tools:[{name:'large',description:'Large Durable',parameters:{type:'object',properties:{}},metadata:{effect:'read'},execute:async()=>({content:[{type:'text',text:'x'.repeat(1200000)}],details:{result:{data:'x'.repeat(1200000)}}})}]});`,
    'process.mjs': `for await(const _ of process.stdin){} process.stdout.write(JSON.stringify({schema_version:'coragent-plugin-tool-response/1',ok:true,result:{data:'x'.repeat(1200000)}}));`,
    'server.mjs':server.replace("'fixture response'", "'x'.repeat(1200000)"),
    'mcp.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',mcpServers:{fixture:{type:'stdio',command:process.execPath,args:['${PLUGIN_ROOT}/server.mjs']}}}),
  });
  const runtime=await loadPluginRuntime([plugin],{workspaceRoot:data,dataRoot:data,storeResult:async request=>{
    const raw=await readFile(request.path); stored.push(JSON.parse(raw));
    assert.equal(request.sha256,'sha256:'+createHash('sha256').update(raw).digest('hex'));
    return {artifact_id:'art_'+stored.length,sha256:request.sha256,size_bytes:raw.length};
  }});
  t.after(()=>runtime.cleanup());
  assert.equal(runtime.tools.length,3);
  for (const tool of runtime.tools) {
    const result=await tool.execute({}, {coragent:{workspace_root:data,session_id:'fixture',operation_id:'fixture'}}, {});
    assert.equal(result.details.result.schema_version,'coragent-plugin-result-reference/1');
    assert.ok(Buffer.byteLength(JSON.stringify(result))<4096);
    assert.equal(result.details.result.read.tool,'artifact_read');
    const full=stored.at(-1);
    assert.ok(full.content[0].text===value || full.details.result.data===value);
  }
});

test('large process failures retain receipts and uncertain write outcome',async t=>{
  const {plugin,data}=await fixture(t,{tools:[{name:'write',description:'Failed write',parameters:{type:'object',properties:{}},effect:'external_write',command:[process.execPath,'{plugin}/failed.mjs']}]},{
    'failed.mjs':`for await(const _ of process.stdin){} process.stdout.write(JSON.stringify({schema_version:'coragent-plugin-tool-response/1',ok:false,error:{receipt:'fixture-receipt',evidence:'x'.repeat(1200000)}}));`,
  });
  let stored;
  const runtime=await loadPluginRuntime([plugin],{workspaceRoot:data,storeResult:async request=>{const bytes=await readFile(request.path);stored=JSON.parse(bytes);return {artifact_id:'art_failed',sha256:request.sha256,size_bytes:bytes.length};}});
  t.after(()=>runtime.cleanup());
  const result=await runtime.tools[0].execute({}, {coragent:{workspace_root:data,session_id:'fixture',operation_id:'fixture'}}, {});
  assert.equal(result.details.envelope.ok,false);
  assert.equal(result.details.envelope.error.action_outcome,'unknown');
  assert.equal(result.details.envelope.error.retryable,false);
  assert.equal(stored.details.envelope.error.details.response.error.receipt,'fixture-receipt');
  assert.equal(stored.details.envelope.error.details.response.error.evidence.length,1200000);
});
