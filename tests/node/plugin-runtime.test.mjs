import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, writeFile, readFile, rm, chmod } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createServer } from 'node:http';
import { verifyPlugin } from '../../apps/agent/resources/plugins.mjs';
import { loadPluginRuntime, capabilityName } from '../../apps/agent/plugins/runtime.mjs';

async function fixture(t, capabilities, files) {
  const root = await mkdtemp(join(tmpdir(), 'extension-runtime-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const manifest = { $schema: 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json',
    name: 'example.extension', version: '1.0.0', extensions: { 'org.coragent': capabilities } };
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
      authenticated = request.headers.authorization === 'Bearer fake-fixture-token';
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
  await runtime.cleanup();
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
