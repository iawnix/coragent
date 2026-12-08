import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { mkdtemp, mkdir, writeFile, readFile, readdir, rm, cp } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { TEST_ROOT, TEST_SOCKET_ROOT, managedPython, pinnedPiSource } from './test-environment.mjs';
import { startQrunFixture } from './qrun-fixture.mjs';
import { create_python_runtime_bridge } from '../../../apps/agent/bridge/client.mjs';

const execute = promisify(execFile);
const packageRoot = resolve(process.env.CORAGENT_TEST_PACKAGE_ROOT || process.cwd());
const delay = () => new Promise(resolve => setTimeout(resolve, 50));

async function runStudy(checkpoint) {
  const root = await mkdtemp(join(TEST_ROOT, 'research-loop-'));
  const sockets = await mkdtemp(join(TEST_SOCKET_ROOT, 'rl-'));
  const saved = { ...process.env };
  let backend, bridge, closeQueue, manager, stopManager = false, fixtureError, sourceIds, scope, started = false, proposed, finalResponses = 0, interrupted = false;
  const calls = [], failures = [];
  const server = createServer(async (request, response) => {
    try {
      let body = ''; for await (const chunk of request) body += chunk;
      const input = JSON.parse(body);
      const envelope = input.messages.findLast(message => typeof message.content === 'string'
        && message.content.startsWith('<runtime_control origin="runtime">'));
      assert.ok(envelope);
      const control = JSON.parse(envelope.content.split('\n')[1]);
      sourceIds ||= control.actual_user_submission_ids;
      assert.ok(sourceIds?.length);
      for (const message of input.messages.filter(message => message.role === 'tool')) {
        let value;
        try { value = JSON.parse(message.content); } catch { continue; }
        if (['waiting', 'submitted'].includes(value.phase)) started = true;
        if (value.phase === 'completion_proposed') proposed = value;
      }
      const last = input.messages.findLast(message => message.role === 'tool');
      if (last && !calls.some(call => call.reply === last.tool_call_id)) {
        const call = calls.find(call => call.id === last.tool_call_id);
        if (call) {
          call.reply = last.tool_call_id;
          let success = false;
          try { success = Boolean(JSON.parse(last.content).phase); } catch {}
          if (!success) {
            let parsed;
            try { parsed = JSON.parse(last.content); } catch {}
            const inner = parsed?.error?.details?.core_error?.tool;
            assert.notEqual(inner, 'task_read');
            assert.notEqual(inner, 'task_begin');
            assert.notEqual(inner, 'task_update');
            assert.notEqual(inner, 'research_read');
            assert.notEqual(inner, 'research_create');
            assert.notEqual(inner, 'job_platforms');
            assert.notEqual(inner, 'job_start');
            assert.notEqual(inner, 'job_status');
            assert.notEqual(inner, 'job_collect');
            assert.notEqual(inner, 'artifact_read');
            assert.notEqual(inner, 'research_result');
            assert.notEqual(inner, 'artifact_create');
            // Keep failures at concrete public assertions rather than looping
            // until a timeout. Detailed output stays in runner-private logs.
            assert.doesNotMatch(last.content, /unchanged midpoint example task/);
            assert.doesNotMatch(last.content, /original task source IDs/);
            assert.doesNotMatch(last.content, /configured local execution target/);
            assert.doesNotMatch(last.content, /Expected one existing research Node/);
            assert.doesNotMatch(last.content, /complete original experiment Node/);
            assert.doesNotMatch(last.content, /Job submission is unresolved/);
            assert.doesNotMatch(last.content, /existing Job did not succeed/);
            assert.doesNotMatch(last.content, /incomplete output evidence/);
            assert.doesNotMatch(last.content, /Missing numerical output/);
            assert.doesNotMatch(last.content, /Invalid parameters/);
            assert.doesNotMatch(last.content, /different parameters/);
            assert.doesNotMatch(last.content, /task_assessment|task_evidence|read_basis|revision_conflict/);
            assert.ok(interrupted, 'only the deliberately interrupted plugin call may fail');
            failures.push(last.content);
          }
        }
      }
      let delta;
      if (control.task?.state === 'completing' || proposed) {
        finalResponses++;
        delta = { role: 'assistant', content: `The three grids agree with the analytic midpoint error and show second-order convergence. Evidence: ${proposed?.result_id || 'the retained completion assessment'}. This polynomial example does not establish general research quality.` };
      } else if (control.task?.state === 'waiting') {
        delta = { role: 'assistant', content: 'Waiting for the existing local Job; the task will continue after it finishes.' };
      } else {
        const description = started ? 'Collect and verify the existing midpoint integration example'
          : 'Start or recover the local midpoint integration example';
        const tool = input.tools.find(item => item.function.description === description);
        assert.ok(tool);
        const args = started ? { user_task_id: control.task.user_task_id } : { source_submission_ids: sourceIds };
        const id = randomUUID(); calls.push({ id, stage: started ? 'finish' : 'start' });
        assert.ok(calls.length < 15, 'recovery must make bounded progress');
        delta = { role: 'assistant', tool_calls: [{ index: 0, id, type: 'function',
          function: { name: tool.function.name, arguments: JSON.stringify(args) } }] };
      }
      response.writeHead(200, { 'content-type': 'text/event-stream' });
      response.end(`data: ${JSON.stringify({ id: 'fixture', object: 'chat.completion.chunk', created: 1, model: 'fixture',
        choices: [{ index: 0, delta, finish_reason: delta.tool_calls ? 'tool_calls' : 'stop' }] })}\n\ndata: [DONE]\n\n`);
    } catch (error) {
      fixtureError ||= error;
      response.writeHead(500); response.end('deterministic fixture failed');
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    process.env.CORAGENT_PYTHON = managedPython();
    process.env.CORAGENT_INSTALL_ROOT = join(root, 'installation');
    process.env.CORAGENT_CREDENTIALS_FILE = join(root, 'credentials.json');
    process.env.CORAGENT_TASK_RECOVERY_BASE_DELAY_MS = '100';
    process.env.CORAGENT_TASK_RECOVERY_MAX_DELAY_MS = '100';
    await writeFile(process.env.CORAGENT_CREDENTIALS_FILE, '{"models":{},"secrets":{}}', { mode: 0o600 });
    delete process.env.CORAGENT_PLUGIN_DIRS;
    delete process.env.CORAGENT_SESSION_PLUGIN_LOCK;
    process.env.PI_AGENT_DIR = process.env.PI_CODING_AGENT_DIR = join(root, 'agent');
    await mkdir(process.env.PI_AGENT_DIR);
    await writeFile(join(process.env.PI_AGENT_DIR, 'models.json'), JSON.stringify({ providers: { fixture: {
      baseUrl: `http://127.0.0.1:${server.address().port}/v1`, apiKey: 'fixture-only', api: 'openai-completions',
      models: [{ id: 'fixture', name: 'Fixture', reasoning: false, input: ['text'], cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200000, maxTokens: 4096 }],
    } } }));
    await writeFile(join(process.env.PI_AGENT_DIR, 'settings.json'), JSON.stringify({ retry: { enabled: false } }));
    const workspaceRoot = join(root, 'workspaces'), workspace = join(workspaceRoot, 'fixture'), source = join(root, 'plugin');
    await execute(managedPython(), [join(packageRoot, 'apps/cli/workspace_mode.py'), '--root', workspace, '--workspace-id', 'fixture']);
    process.env.CORAGENT_JOB_CONFIG = join(root, 'job.toml');
    closeQueue = await startQrunFixture(process.env.CORAGENT_JOB_CONFIG, workspace);
    await cp(join(packageRoot, 'examples/plugins/research-loop'), source, { recursive: true });
    // Test-only interception after a real Core commit, before the plugin sees
    // its result. Production plugin has no crash switches or test callbacks.
    if (checkpoint) {
      await cp(join(source, 'extension.mjs'), join(source, 'workflow.mjs'));
      await writeFile(join(source, 'extension.mjs'), `import factory from './workflow.mjs';
        import {writeFile} from 'node:fs/promises';
        export default host => {
          const extension = factory(host);
          return {...extension, tools: extension.tools.map(tool => ({...tool, async execute(args, api, context) {
            const original = api.coragent.core;
            const core = {...original, async call(command, params, options) {
              const response = await original.call(command, params, options);
              if (command === ${JSON.stringify(checkpoint)}) {
                try {
                  await writeFile(host.workspaceRoot + '/checkpoint.json', JSON.stringify({pid:process.pid, command, result:response.details.result}), {flag:'wx'});
                } catch (error) { if(error.code === 'EEXIST') return response; throw error; }
                await new Promise(() => {});
              }
              return response;
            }};
            return tool.execute(args, {...api, coragent:{...api.coragent, core}}, context);
          }}))};
        };`);
      const files = {};
      for (const name of await readdir(source)) if (name !== 'resources.json') {
        files[name] = 'sha256:' + createHash('sha256').update(await readFile(join(source, name))).digest('hex');
      }
      await writeFile(join(source, 'resources.json'), JSON.stringify({ schema_version: 'coragent-resources/1', files }));
    }
    await execute(managedPython(), ['-B', join(packageRoot, 'packaging/coragent_packaging/installer/installer.py'),
      'install', 'plugin', 'install', source, '--install-root', process.env.CORAGENT_INSTALL_ROOT, '--json']);
    const { createCoRAgentHarnessBackend } = await import(pathToFileURL(join(packageRoot, 'apps/agent/runtime/backend.mjs')));
    const options = { sourceRoot: pinnedPiSource(), packageRoot, workspaceRoot, serverDirectory: sockets,
      sessionDir: join(root, 'sessions'), stateRoot: join(root, 'state'), model: { provider: 'fixture', id: 'fixture' } };
    backend = await createCoRAgentHarnessBackend(options);
    const session = (await backend.createSession({ workspace_id: 'fixture', model: options.model })).session.session_id;
    scope = { workspace_id: 'fixture', session_id: session };
    bridge = create_python_runtime_bridge({ workspace_root: workspace, workspace_id: 'fixture' });
    // The backend owns sessions, not scheduler observation. Run the real Job
    // Manager independently so Task Controller can consume durable Job state.
    manager = (async () => {
      while (!stopManager) {
        await execute(managedPython(), ['-B', join(packageRoot, 'apps/cli/job_manager.py'),
          'tick', '--root', workspace, '--timeout-seconds', '5'], { timeout: 15000 });
        await new Promise(resolve => setTimeout(resolve, 250));
      }
    })().catch(error => { fixtureError ||= error; });
    await backend.sendInput({ ...scope, client_message_id: 'begin-study',
      text: 'Run the local midpoint integration example on the three fixed grids, verify convergence, and report the evidence.', mode: 'auto' });
    let captured, taskId;
    if (checkpoint) {
      // This backend-only fixture has no Host event delivery. Its real Task
      // Controller discovers durable Job completion on the 30-second poll;
      // allow two polls plus startup time before declaring a lost checkpoint.
      const checkpointDeadline = Date.now() + 75_000;
      while (Date.now() < checkpointDeadline) {
        if (fixtureError) throw fixtureError;
        captured = await readFile(join(workspace, 'checkpoint.json'), 'utf8').then(JSON.parse).catch(() => null);
        if (captured) break;
        await delay();
      }
      assert.ok(captured, 'must reach the requested committed Core boundary');
      taskId = (await backend.monitor('monitor/overview', scope)).task.user_task_id;
      process.kill(captured.pid, 'SIGKILL');
      interrupted = true;
      await backend.close(); backend = null;
      for (let tick = 0; tick < 400; tick++) {
        const status = await bridge.execute_command('job_status', { job_id: captured.result.job_id });
        if (status.state === 'succeeded') break;
        await delay();
      }
      assert.equal((await bridge.execute_command('job_status', { job_id: captured.result.job_id })).state, 'succeeded',
        'the real Job finishes while the Worker is stopped');
      const memory = await bridge.execute_command('research_search', { kind: 'result' });
      assert.equal(memory.total, 0, 'the crash happens before publishing a research Result');
      if (checkpoint === 'job_collect') {
        assert.equal(captured.result.result_receipt.collection_state, 'complete');
        assert.ok(captured.result.artifacts.length >= 2);
      }
      backend = await createCoRAgentHarnessBackend(options);
    }
    let overview;
    for (let tick = 0; tick < 800; tick++) {
      if (fixtureError) throw fixtureError;
      overview = await backend.monitor('monitor/overview', scope);
      if (overview.task?.state === 'completed') break;
      await delay();
    }
    assert.equal(overview.task?.state, 'completed');
    if (taskId) assert.equal(overview.task.user_task_id, taskId);
    assert.ok(proposed);
    assert.equal(finalResponses, 1, 'successful completion requires one delivered final response');
    assert.equal(failures.length, checkpoint ? 1 : 0, 'only the deliberately interrupted outer tool may fail');
    assert.equal(overview.jobs.counts.total, 1);
    if (captured) assert.equal(proposed.job_id, captured.result.job_id);
    const nodes = await bridge.execute_command('research_search', { kind: 'node' });
    const results = await bridge.execute_command('research_search', { kind: 'result' });
    assert.equal(nodes.total, 1); assert.equal(results.total, 1);
    const collection = await bridge.execute_command('job_collect', { job_id: proposed.job_id });
    const executions = collection.artifacts.find(artifact => artifact.provenance.source_path.endsWith('/executions.txt'));
    assert.ok(executions);
    assert.equal((await bridge.execute_command('artifact_read', { artifact_id: executions.artifact_id })).content, 'executed\n',
      'recovery must not execute the computation a second time');
    const taskDetail = await backend.monitor('monitor/task/read', { ...scope, user_task_id: overview.task.user_task_id });
    assert.equal(taskDetail.task.completion[0].status, 'met');
    assert.ok(taskDetail.task.completion[0].evidence_refs.includes(proposed.result_id));
    const originalRefs = collection.artifacts.map(artifact => artifact.artifact_id);
    if (checkpoint === 'job_collect') assert.deepEqual(originalRefs, captured.result.artifacts.map(artifact => artifact.artifact_id));
    await backend.close(); backend = await createCoRAgentHarnessBackend(options);
    assert.equal((await backend.monitor('monitor/overview', scope)).task.state, 'completed');
    assert.equal((await bridge.execute_command('research_search', { kind: 'result' })).total, 1);
  } finally {
    stopManager = true;
    await manager;
    await backend?.close();
    await bridge?.close();
    await closeQueue?.();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
    await rm(root, { recursive: true, force: true }); await rm(sockets, { recursive: true, force: true });
  }
}

test('installed research loop completes without interruption', { timeout: 240000 }, () => runStudy(null));
test('installed research loop recovers after Job submission', { timeout: 240000 }, () => runStudy('job_start'));
test('installed research loop recovers after output collection', { timeout: 240000 }, () => runStudy('job_collect'));
