import assert from 'node:assert/strict';
import test from 'node:test';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { Harness, MemoryStorage, createRegistry, defineExtension, hook, section, GenerationTask } from '@earendil-works/pi-durable';
import { createModels, fauxProvider, fauxAssistantMessage } from '@earendil-works/pi-ai';
import { TODO_CONTEXT as context } from '@earendil-works/chord/context';
import { TEST_ROOT } from './test-environment.mjs';
import { verifyPlugin } from '../../../apps/agent/resources/plugins.mjs';
import { loadPluginRuntime } from '../../../apps/agent/plugins/runtime.mjs';
import { wrapToolForHarness } from '../../../apps/agent/tools/envelope.mjs';
import { createToolExecutionContext } from '../../../apps/agent/tools/context.mjs';

test('independent Durable extension uses host Pi API, native hooks, sections and wrapped tools', { timeout: 30000 }, async t => {
  const root = await mkdtemp(join(TEST_ROOT, 'durable-plugin-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = await mkdtemp(join(TEST_ROOT, 'durable-workspace-'));
  t.after(() => rm(workspace, { recursive: true, force: true }));
  const files = {
    'plugin.json': JSON.stringify({ $schema: 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json', name: 'independent',
      version: '1.0.0', extensions: { 'org.coragent': { durable: ['extension.mjs'] } } }),
    'extension.mjs': `import {writeFile} from 'node:fs/promises';
      export default host => ({
        sections:[host.pi.section('fixture_section',()=> 'Independent plugin context')],
        hooks:[host.pi.hook(host.pi.GenerationTask,{beforeRequest:()=>writeFile(host.workspaceRoot+'/hook','called').then(()=>undefined)})],
        tools:[{name:'inspect',description:'Inspect trusted operation',parameters:{type:'object',properties:{}},metadata:{effect:'read'},
          execute:async(_args,api)=>{await writeFile(host.workspaceRoot+'/operation',api.coragent.operation_id);
            return {content:[{type:'text',text:'fixture evidence'}]};}}],
        dispose:()=>writeFile(host.workspaceRoot+'/closed','yes')
      });`,
  };
  for (const [name, value] of Object.entries(files)) await writeFile(join(root, name), value);
  await writeFile(join(root, 'resources.json'), JSON.stringify({ schema_version: 'coragent-resources/1',
    files: Object.fromEntries(Object.entries(files).map(([name, value]) => [name, 'sha256:' + createHash('sha256').update(value).digest('hex')])) }));
  const plugin = await verifyPlugin(root);
  const runtime = await loadPluginRuntime([plugin], { workspaceRoot: workspace, durableApi: { defineExtension, hook, section, GenerationTask } });
  t.after(() => runtime.cleanup());
  assert.deepEqual(runtime.diagnostics, []);
  const registry = createRegistry();
  for (const extension of runtime.extensions) registry.install(defineExtension(extension));
  const trusted = createToolExecutionContext({ workspace_root: workspace, session_id: 'fixture',
    allowed_authorities: ['external_side_effect'], allowed_effects: ['read'] });
  registry.install(defineExtension({ name: 'wrapped-plugin-tools', tools: runtime.tools.map(tool => wrapToolForHarness(tool,
    { toolContext: trusted, invocation: api => ({ workspaceRoot: workspace, sessionId: 'fixture', operationId: String(api.taskId) }) })) }));
  const faux = fauxProvider(), models = createModels();
  models.setProvider(faux.provider);
  const harness = await Harness.open(new MemoryStorage(), { models, registry, settings: { retry: { enabled: false } } }, context);
  t.after(() => harness.close(context));
  const conversation = await harness.root(context, { agent: { model: { provider: 'faux', modelId: 'faux-1' } } });
  faux.setResponses([{ ...fauxAssistantMessage(''), stopReason: 'toolUse',
    content: [{ type: 'toolCall', id: 'fixture-call', name: runtime.tools[0].name, arguments: {} }] }, fauxAssistantMessage('done')]);
  await conversation.submit({ type: 'input', content: 'Inspect the fixture' }, context);
  await conversation.waitForIdle(context);
  assert.equal(await readFile(join(workspace, 'hook'), 'utf8'), 'called');
  assert.match(await readFile(join(workspace, 'operation'), 'utf8'), /^\d+$/);
  await harness.close(context);
  await runtime.cleanup();
  assert.equal(await readFile(join(workspace, 'closed'), 'utf8'), 'yes');
});
