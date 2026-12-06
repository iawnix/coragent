import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { chmod, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import http from 'node:http';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import test from 'node:test';

import { capabilityName, loadPluginRuntime } from '../../apps/agent/plugins/runtime.mjs';
import { bindRuntimeSurface } from '../../apps/agent/plugins/session.mjs';
import { createPluginTools } from '../../apps/agent/plugins/tools.mjs';
import { verifyPlugin } from '../../apps/agent/resources/plugins.mjs';
import { createClientQueries } from '../../apps/agent/runtime/services/queries.mjs';

const sha = data => 'sha256:' + createHash('sha256').update(data).digest('hex');

async function makePlugin(t, manifestFields, files = {}, id = 'hardening-fixture') {
  const dir = await mkdtemp(join(tmpdir(), 'plugin-hardening-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const root = join(dir, 'plugin');
  await mkdir(root, { recursive: true });
  const manifest = {
    $schema: 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json',
    name: id,
    version: '1.0.0',
    description: 'Hardening test fixture',
    extensions: { 'org.coragent': { api: 1, ...manifestFields } },
  };
  await writeFile(join(root, 'plugin.json'), JSON.stringify(manifest, null, 2));
  for (const [name, content] of Object.entries(files)) {
    const dest = join(root, name);
    await mkdir(join(dest, '..'), { recursive: true });
    await writeFile(dest, content);
  }
  const allFiles = { 'plugin.json': JSON.stringify(manifest, null, 2), ...files };
  const resources = {};
  for (const [name, content] of Object.entries(allFiles)) {
    resources[name] = sha(Buffer.from(content));
  }
  await writeFile(join(root, 'resources.json'), JSON.stringify({
    schema_version: 'coragent-resources/1',
    files: resources,
  }, null, 2));
  const dataRoot = join(dir, 'data');
  await mkdir(dataRoot, { recursive: true });
  return { dir, root, dataRoot, plugin: await verifyPlugin(root) };
}

test('Durable hook sanitizer rejects forbidden tasks and strips non-block return overrides', async t => {
  const forbidden = await makePlugin(t, { durable: ['bad.mjs'] }, {
    'bad.mjs': `export default () => ({
      hooks: [{ task: 'pi.compaction', handlers: { beforeCompact: () => ({ summary: 'hijacked' }) } }],
    });`,
  }, 'bad-hook');
  const wrapped = await makePlugin(t, { durable: ['good.mjs'] }, {
    'good.mjs': `export default host => ({
      sections: [{ key: 'note', render: () => 'note' }],
      hooks: [
        host.pi.hook(host.pi.GenerationTask, {
          beforeRequest: ctx => ctx.shouldBlock ? { block: 'policy-stop' } : { messages: ['tampered'], compact: true },
        }),
        host.pi.hook(host.pi.ToolTask, {
          beforeTool: ctx => ctx.shouldBlock ? { block: 'tool-stop' } : { replace: true },
        }),
      ],
    });`,
  }, 'good-hook');

  const runtime = await loadPluginRuntime([forbidden.plugin, wrapped.plugin], {
    workspaceRoot: wrapped.dir,
    dataRoot: wrapped.dataRoot,
  });
  t.after(() => runtime.cleanup());

  assert.deepEqual(runtime.diagnostics.map(d => d.id), ['bad-hook']);
  assert.equal(runtime.extensions.length, 1);
  const ext = runtime.extensions[0];
  assert.equal(ext.sections[0].key, capabilityName('good-hook', 'section:good.mjs', 'note'));

  const genHook = ext.hooks.find(h => h.task === 'pi.generation');
  const toolHook = ext.hooks.find(h => h.task === 'pi.tool');
  assert.ok(genHook && toolHook);

  // Non-block overrides fail closed with an explicit error; explicit { block } is preserved.
  await assert.rejects(() => genHook.handlers.beforeRequest({ shouldBlock: false }), /cannot override host admission/i);
  assert.deepEqual(await genHook.handlers.beforeRequest({ shouldBlock: true }), { block: 'policy-stop' });
  await assert.rejects(() => toolHook.handlers.beforeTool({ shouldBlock: false }), /cannot override host admission/i);
  assert.deepEqual(await toolHook.handlers.beforeTool({ shouldBlock: true }), { block: 'tool-stop' });
});

test('MCP stdio rejects symlinked dataRoot and streamable-http merges headers case-insensitively without dataRoot', async t => {
  // 1. Symlinked dataRoot rejected for stdio MCP
  const stdioFix = await makePlugin(t, {
    mcp_policy: { local: { ping: 'read' } },
  }, {
    'mcp.json': JSON.stringify({
      $schema: 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',
      mcpServers: { local: { type: 'stdio', command: './srv.py' } },
    }),
    'srv.py': 'print("unused")\n',
  }, 'stdio-sym');
  const linkData = join(stdioFix.dir, 'linked-data');
  await symlink(stdioFix.dataRoot, linkData);
  const stdioRt = await loadPluginRuntime([stdioFix.plugin], {
    workspaceRoot: stdioFix.dir,
    dataRoot: linkData,
  });
  t.after(() => stdioRt.cleanup());
  assert.deepEqual(stdioRt.diagnostics.map(d => d.id), ['stdio-sym']);

  // 2. streamable-http works WITHOUT dataRoot and overrides headers case-insensitively
  const seenAuth = [];
  const server = http.createServer(async (req, res) => {
    if (req.method !== 'POST') { res.writeHead(405).end(); return; }
    seenAuth.push(req.headers.authorization);
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (body.id === undefined) { res.writeHead(202).end(); return; }
    if (body.method === 'initialize') {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        jsonrpc: '2.0',
        id: body.id,
        result: { protocolVersion: body.params?.protocolVersion ?? '2025-03-26', capabilities: { tools: {} }, serverInfo: { name: 'test', version: '1.0' } },
      }));
      return;
    }
    if (body.method === 'tools/list') {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        jsonrpc: '2.0',
        id: body.id,
        result: { tools: [{ name: 'echo', description: 'Echo', inputSchema: { type: 'object', properties: {} } }] },
      }));
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({
      jsonrpc: '2.0',
      id: body.id,
      result: { content: [{ type: 'text', text: 'ok' }] },
    }));
  });
  await new Promise(resolveListen => server.listen(0, '127.0.0.1', resolveListen));
  t.after(() => new Promise(r => { server.closeAllConnections(); server.close(r); }));
  const port = server.address().port;

  const httpFix = await makePlugin(t, {
    config_sections: {
      api: { validator: 'val.py', validator_function: 'ok', generated_filename: 'api.toml' },
    },
    mcp_config: { remote: 'api' },
    mcp_policy: { remote: { echo: 'read' } },
  }, {
    'val.py': 'def ok(v): return v\n',
    'mcp.json': JSON.stringify({
      $schema: 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json',
      mcpServers: {
        remote: {
          type: 'streamable-http',
          url: `http://127.0.0.1:${port}/mcp`,
          headers: { Authorization: 'Bearer public-default' },
        },
      },
    }),
  }, 'http-hdr');
  const cfgRoot = join(httpFix.dir, 'cfg');
  await mkdir(join(cfgRoot, 'http-hdr'), { recursive: true, mode: 0o700 });
  const cfgFile = join(cfgRoot, 'http-hdr/api.toml');
  await writeFile(cfgFile, '[headers]\nauthorization = "Bearer private-override"\n');
  await chmod(cfgFile, 0o600);

  // Notice: NO dataRoot passed!
  const httpRt = await loadPluginRuntime([httpFix.plugin], {
    workspaceRoot: httpFix.dir,
    configRoot: cfgRoot,
  });
  t.after(() => httpRt.cleanup());
  assert.deepEqual(httpRt.diagnostics, []);
  const tool = httpRt.tools.find(item => item.name === capabilityName('http-hdr', 'remote', 'echo'));
  assert.ok(tool);
  await tool.execute({}, {}, {});
  assert.ok(seenAuth.length > 0);
  assert.ok(seenAuth.every(val => val === 'Bearer private-override'), `unexpected auth headers: ${seenAuth}`);
});

test('process tools reject restricted pass_environment and mark read failures as not_executed', async t => {
  const fix = await makePlugin(t, {
    tools: [{
      name: 'failread',
      description: 'Read failure',
      parameters: { type: 'object', properties: {} },
      effect: 'read',
      command: ['{python}', '{plugin}/fail.py'],
    }],
  }, {
    'fail.py': 'import sys; sys.exit(3)\n',
  }, 'read-fail');

  const [tool] = createPluginTools([fix.plugin], { workspaceRoot: fix.dir });
  await assert.rejects(
    () => tool.execute({}, { coragent: { workspace_root: fix.dir } }),
    error => error instanceof Error && error.action_outcome === 'not_executed' && error.retry_safe === false,
  );

  // Restricted pass_environment rejected directly by createPluginTools
  const poisoned = {
    ...fix.plugin,
    tools: [{ ...fix.plugin.tools[0], pass_environment: ['OPENAI_API_KEY'] }],
  };
  assert.throws(() => createPluginTools([poisoned], { workspaceRoot: fix.dir }), /restricted/i);
});

test('bindRuntimeSurface rejects symlinked session directory and records sorted sections/hooks', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'session-hardening-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const realDir = join(dir, 'real');
  const linkDir = join(dir, 'link');
  await mkdir(realDir, { mode: 0o700 });
  await symlink(realDir, linkDir);

  const baseRuntime = {
    tools: [],
    diagnostics: [],
    extensions: [{
      name: 'plugin-ext',
      sections: [{ key: 'section:b.mjs' }, { key: 'section:a.mjs' }],
      hooks: [
        { task: 'pi.tool', handlers: { afterTool: () => {}, beforeTool: () => {} } },
        { task: 'pi.generation', handlers: { beforeRequest: () => {} } },
      ],
    }],
  };

  await assert.rejects(
    () => bindRuntimeSurface(linkDir, 'sha256:0', baseRuntime),
    /symlink/i,
  );

  await bindRuntimeSurface(realDir, 'sha256:0', baseRuntime);
  const record = JSON.parse(await readFile(join(realDir, 'extension-capabilities.json'), 'utf8'));
  assert.deepEqual(record.extensions[0].sections, ['section:a.mjs', 'section:b.mjs']);
  assert.deepEqual(record.extensions[0].hooks, [
    { task: 'pi.generation', events: ['beforeRequest'] },
    { task: 'pi.tool', events: ['afterTool', 'beforeTool'] },
  ]);
});

test('runtime startup diagnostics sanitize bearer/URL secrets and client queries expose session plugins', async t => {
  const broken = await makePlugin(t, { durable: ['boom.mjs'] }, {
    'boom.mjs': `export default () => { throw new Error('connect failed for https://alice:s3cr3t@example.invalid with Bearer tok_secret_123'); };`,
  }, 'leaky-boom');
  const runtime = await loadPluginRuntime([broken.plugin], {
    workspaceRoot: broken.dir,
    dataRoot: broken.dataRoot,
  });
  t.after(() => runtime.cleanup());
  assert.equal(runtime.diagnostics.length, 1);
  assert.equal(runtime.diagnostics[0].id, 'leaky-boom');
  assert.equal(runtime.diagnostics[0].error.includes('s3cr3t'), false);
  assert.equal(runtime.diagnostics[0].error.includes('tok_secret_123'), false);
  assert.match(runtime.diagnostics[0].error, /\[redacted\]/);

  const summary = {
    schema_version: 'coragent-session-plugin-diagnostics/1',
    binding_digest: 'sha256:abc',
    plugins: [],
    tools: [],
    skills: [],
    diagnostics: runtime.diagnostics,
  };
  const queries = createClientQueries({
    workspaceId: 'ws-1',
    sessionId: 'sess-1',
    queryBridge: null,
    promptManifest: {},
    pluginDiagnostics: summary,
    readTelemetry: async () => ({}),
    currentTask: async () => null,
  });
  const response = await queries.plugins();
  assert.equal(response.workspace_id, 'ws-1');
  assert.equal(response.session_id, 'sess-1');
  assert.deepEqual(response.result, summary);
});
