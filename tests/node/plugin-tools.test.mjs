import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { verifyPlugin, loadInstalledPlugins } from '../../apps/agent/resources/plugins.mjs';
import { createPluginTools } from '../../apps/agent/plugins/tools.mjs';
import { capabilityName } from '../../apps/agent/plugins/names.mjs';
import { wrapToolForHarness } from '../../apps/agent/tools/envelope.mjs';
import { createToolExecutionContext } from '../../apps/agent/tools/context.mjs';

async function fixture(t, source, effect = 'read') {
  const root = await mkdtemp(join(tmpdir(), 'plugin-tools-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const pluginRoot = join(root, 'plugin');
  await mkdir(pluginRoot);
  const manifest = { $schema: 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json', name: 'external-demo', version: '1.0.0', extensions: { 'org.coragent': {
    tools: [{ name: 'inspect', description: 'Inspect the bound context.', parameters: { type: 'object', properties: { value: { type: 'string' } }, required: ['value'], additionalProperties: false },
      command: [process.execPath, '{plugin}/tool.mjs'], effect, timeout_seconds: 1 }] } } };
  await writeFile(join(pluginRoot, 'tool.mjs'), source);
  await writeFile(join(pluginRoot, 'plugin.json'), JSON.stringify(manifest));
  const files = {};
  for (const name of ['plugin.json', 'tool.mjs']) files[name] = `sha256:${createHash('sha256').update(await readFile(join(pluginRoot, name))).digest('hex')}`;
  await writeFile(join(pluginRoot, 'resources.json'), JSON.stringify({ schema_version: 'coragent-resources/1', files }));
  const plugin = await verifyPlugin(pluginRoot);
  const [tool] = createPluginTools([plugin], { getTaskBinding: async () => ({ user_task_id: 'task-fixture' }) });
  const context = createToolExecutionContext({ workspace_root: root, session_id: 'session-fixture',
    allowed_authorities: ['external_side_effect'], allowed_effects: ['read', 'external_write'] });
  const wrapped = wrapToolForHarness(tool, { toolContext: context,
    invocation: () => ({ workspaceRoot: root, sessionId: 'session-fixture', operationId: 'operation-fixture' }) });
  return { root, pluginRoot, plugin, tool, wrapped, context };
}

const echo = `let raw=''; for await (const part of process.stdin) raw+=part; const request=JSON.parse(raw);
process.stdout.write(JSON.stringify({schema_version:'coragent-plugin-tool-response/1',ok:true,result:{value:request.arguments.value,context:request.context,plugin:request.plugin}}));`;

test('external tool uses the core envelope, trusted workspace/task identity and pinned plugin revision', async t => {
  const { wrapped, plugin, root } = await fixture(t, echo);
  const result = await wrapped.execute({ value: 'ok' }, { callId: 'call-fixture' }, {});
  assert.equal(result.isError, undefined);
  assert.equal(result.details.result.context.workspace_root, root);
  assert.equal(result.details.result.context.operation_id, 'operation-fixture');
  assert.equal(result.details.result.context.task.user_task_id, 'task-fixture');
  assert.equal(result.details.plugin.digest, plugin.digest);
  assert.equal(wrapped.name, capabilityName('external-demo', 'process', 'inspect'));
});

test('plugin tools cannot bypass the core effect policy', async t => {
  const { tool, root } = await fixture(t, echo, 'external_write');
  const wrapped = wrapToolForHarness(tool, { toolContext: createToolExecutionContext({ workspace_root: root,
    session_id: 'session-fixture', allowed_authorities: ['external_side_effect'], allowed_effects: ['read'] }),
    invocation: () => ({ operationId: 'operation-fixture' }) });
  const result = await wrapped.execute({ value: 'ok' }, { callId: 'call-fixture' }, {});
  assert.equal(result.isError, true);
  assert.equal(result.details.envelope.error.code, 'tool_effect_denied');
  assert.equal(wrapped.replay, 'unsafe');
});

test('changed plugin resources are refused before tool execution', async t => {
  const { wrapped, pluginRoot } = await fixture(t, echo);
  await writeFile(join(pluginRoot, 'tool.mjs'), 'process.exit(0)');
  const result = await wrapped.execute({ value: 'ok' }, { callId: 'call-fixture' }, {});
  assert.equal(result.isError, true);
  assert.match(result.output[0].text, /integrity/);
});

test('plugin timeout has an uncertain write outcome and no automatic replay', async t => {
  const { wrapped } = await fixture(t, 'setInterval(()=>{},1000);', 'external_write');
  const result = await wrapped.execute({ value: 'ok' }, { callId: 'call-fixture' }, {});
  assert.equal(result.isError, true);
  assert.equal(result.details.envelope.error.action_outcome, 'unknown');
  assert.equal(result.details.envelope.error.retryable, false);
});

test('corrupt optional plugin produces diagnostics without blocking healthy discovery', async t => {
  const { pluginRoot, plugin } = await fixture(t, echo);
  await writeFile(join(pluginRoot, 'tool.mjs'), 'changed');
  const loaded = await loadInstalledPlugins({ pluginDirs: [pluginRoot] });
  assert.equal(loaded.length, 0);
  assert.equal(loaded.diagnostics.length, 1);
  await assert.rejects(loadInstalledPlugins({ pluginDirs: [pluginRoot], strict: true }), /digest mismatch/);
  assert.equal(plugin.id, 'external-demo');
});
