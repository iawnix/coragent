import { startQrunFixture } from './qrun-fixture.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { TEST_ROOT, TEST_SOCKET_ROOT, managedPython, pinnedPiSource, assertInstalledRuntime } from './test-environment.mjs';

const execute = promisify(execFile);
const packageRoot = resolve(process.env.CORAGENT_TEST_PACKAGE_ROOT || process.cwd());

test('installed plugin uses real Worker Core services and retained APIs expire after return', { timeout: 240000 }, async () => {
  await assertInstalledRuntime(packageRoot);
  const root = await mkdtemp(join(TEST_ROOT, 'plugin-core-'));
  const sockets = await mkdtemp(join(TEST_SOCKET_ROOT, 'pc-'));
  const saved = { ...process.env };
  let backend, closeQueue, receivedTool = false;
  const server = createServer(async (request, response) => {
    let body = ''; for await (const chunk of request) body += chunk;
    const input = JSON.parse(body);
    const latestUser = input.messages.findLastIndex(message => message.role === 'user'
      && typeof message.content === 'string' && !/^<(research_context|runtime_control)\b/.test(message.content));
    const toolReply = input.messages.slice(latestUser + 1).find(message => message.role === 'tool');
    const tool = input.tools?.find(item => item.function.description === 'Exercise Core services');
    if (toolReply) receivedTool = true;
    const delta = toolReply || !tool ? { role: 'assistant', content: 'Done' }
      : { role: 'assistant', tool_calls: [{ index: 0, id: randomUUID(), type: 'function', function: { name: tool.function.name, arguments: '{}' } }] };
    response.writeHead(200, { 'content-type': 'text/event-stream' });
    response.end(`data: ${JSON.stringify({ id: 'fixture', object: 'chat.completion.chunk', created: 1, model: 'fixture',
      choices: [{ index: 0, delta, finish_reason: delta.tool_calls ? 'tool_calls' : 'stop' }] })}\n\ndata: [DONE]\n\n`);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    process.env.CORAGENT_PYTHON = managedPython();
    process.env.CORAGENT_INSTALL_ROOT = join(root, 'installation');
    process.env.CORAGENT_CREDENTIALS_FILE = join(root, 'credentials.json');
    await writeFile(process.env.CORAGENT_CREDENTIALS_FILE, '{"models":{},"secrets":{}}', { mode: 0o600 });
    delete process.env.CORAGENT_PLUGIN_DIRS;
    delete process.env.CORAGENT_SESSION_PLUGIN_LOCK;
    process.env.PI_AGENT_DIR = process.env.PI_CODING_AGENT_DIR = join(root, 'agent');
    await mkdir(process.env.PI_AGENT_DIR);
    await writeFile(join(process.env.PI_AGENT_DIR, 'models.json'), JSON.stringify({ providers: { fixture: {
      baseUrl: `http://127.0.0.1:${server.address().port}/v1`, apiKey: 'fixture-only', api: 'openai-completions',
      models: [{ id: 'fixture', name: 'Fixture', reasoning: false, input: ['text'], cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200000, maxTokens: 4096 }],
    } } }));
    const workspaceRoot = join(root, 'workspaces'), workspace = join(workspaceRoot, 'fixture'), source = join(root, 'plugin');
    await mkdir(source);
    await execute(managedPython(), [join(packageRoot, 'apps/cli/workspace_mode.py'), '--root', workspace, '--workspace-id', 'fixture']);
    process.env.CORAGENT_JOB_CONFIG=join(root,'job.toml');
    closeQueue=await startQrunFixture(process.env.CORAGENT_JOB_CONFIG,root);
    const files = {
      'plugin.json': JSON.stringify({ $schema: 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json', name: 'core-fixture', version: '1.0.0',
        extensions: { 'org.coragent': { api: 1, durable: ['extension.mjs'] } } }),
      'extension.mjs': `import {writeFile} from 'node:fs/promises'; import {createHash} from 'node:crypto';
        export default host => {
          let previous;
          return {tools:[{name:'exercise',description:'Exercise Core services',parameters:{type:'object',properties:{},additionalProperties:false},metadata:{effect:'external_write'},
          execute:async(_args,api)=>{
            const core=api.coragent.core;
            if(core.version!==host.coreApiVersion) throw new Error('Version mismatch');
            let expired=null;
            if(previous) { try { await previous.call('research_read',{}, {key:'late'}); } catch(error) { expired=error.code; } }
            const task=await core.call('task_read',{}, {key:'task'});
            const created=await core.call('research_create',{goal:'Plugin research evidence'}, {key:'node'});
            const repeated=await core.call('research_create',{goal:'Plugin research evidence'}, {key:'node'});
            if(created.details.result.node.id!==repeated.details.result.node.id) throw new Error('Duplicate write');
            const nodeId=created.details.result.node.id;
            await core.call('research_read',{ref:nodeId}, {key:'read'});
            await core.call('research_update',{node_id:nodeId,note:'Verified plugin service write'}, {key:'note'});
            const prepared=JSON.stringify({request_id:'plugin-'+api.coragent.operation_id,command:[${JSON.stringify(managedPython())},'-c',"from pathlib import Path;Path('result.txt').write_text('plugin job')"],outputs:[{path:'result.txt',required:true}]});
            const path=host.workspaceRoot+'/prepared.json'; await writeFile(path,prepared);
            const started=await core.call('job_start',{node_id:nodeId,request_file:path,request_sha256:createHash('sha256').update(prepared).digest('hex')},{key:'job'});
            const jobId=started.details.result.job_id;
            let state;
            try {
              for(let i=0;i<200;i++) {state=(await core.call('job_status',{job_id:jobId},{key:'status-'+i})).details.result.state;if(['succeeded','failed','timed_out'].includes(state))break;await new Promise(r=>setTimeout(r,20));}
              if(state!=='succeeded')throw new Error('Fixture Job did not succeed');
              await core.call('job_collect',{job_id:jobId},{key:'collect'});
            } finally {await core.call('job_cancel',{job_id:jobId},{key:'cancel'});}
            const artifact=await core.call('artifact_create',{name:'evidence.txt',content:'Deterministic evidence'}, {key:'artifact'});
            const read=await core.call('artifact_read',{artifact_id:artifact.details.result.artifact_id}, {key:'read-artifact'});
            const result={nodeId,artifact:artifact.details.result,read:read.details.result,task:task.details.result,workspace:core.workspace,expired};
            previous=core;
            await writeFile(host.workspaceRoot+'/plugin-result.json',JSON.stringify(result));
            return {content:[{type:'text',text:JSON.stringify(result)}],details:{result}};
          }}]};
        };`,
    };
    for (const [name, value] of Object.entries(files)) await writeFile(join(source, name), value);
    await writeFile(join(source, 'resources.json'), JSON.stringify({ schema_version: 'coragent-resources/1', files: Object.fromEntries(
      Object.entries(files).map(([name, value]) => [name, 'sha256:' + createHash('sha256').update(value).digest('hex')])) }));
    await execute(managedPython(), ['-B', join(packageRoot, 'packaging/coragent_packaging/installer/installer.py'),
      'install', 'plugin', 'install', source, '--install-root', process.env.CORAGENT_INSTALL_ROOT, '--json']);
    const { createCoRAgentHarnessBackend } = await import(pathToFileURL(join(packageRoot, 'apps/agent/runtime/backend.mjs')));
    backend = await createCoRAgentHarnessBackend({ sourceRoot: pinnedPiSource(), packageRoot, workspaceRoot,
      serverDirectory: sockets, sessionDir: join(root, 'sessions'), stateRoot: join(root, 'state'), model: { provider: 'fixture', id: 'fixture' } });
    const session = (await backend.createSession({ workspace_id: 'fixture', model: { provider: 'fixture', id: 'fixture' } })).session.session_id;
    for (let i = 0; i < 2; i++) {
      await rm(join(workspace, 'plugin-result.json'), { force: true });
      receivedTool = false;
      await backend.sendInput({ workspace_id: 'fixture', session_id: session, client_message_id: randomUUID(), text: 'Exercise the Core API', mode: 'auto' });
      const deadline = Date.now() + 60000;
      while (Date.now() < deadline) {
        if (receivedTool && !(await backend.readSession('fixture', session)).session.is_streaming) break;
        await new Promise(resolve => setTimeout(resolve, 20));
      }
      assert.equal(receivedTool, true);
      assert.equal((await backend.readSession('fixture', session)).session.is_streaming, false);
      const result = JSON.parse(await readFile(join(workspace, 'plugin-result.json'), 'utf8'));
      assert.equal(result.nodeId, `node_${i + 1}`);
      assert.equal(result.task, null);
      assert.equal(result.workspace.workspace_id, 'fixture');
      assert.equal(result.workspace.session_id, session);
      assert.equal(result.read.content, 'Deterministic evidence');
      assert.equal(result.expired, i ? 'plugin_core_scope_closed' : null);
    }
  } finally {
    await backend?.close();
    await closeQueue?.();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
    await rm(root, { recursive: true, force: true }); await rm(sockets, { recursive: true, force: true });
  }
});
