import assert from 'node:assert/strict';
import test from 'node:test';
import { createCoreServices } from '../../apps/agent/plugins/core-services.mjs';
import { createToolExecutionContext } from '../../apps/agent/tools/context.mjs';
import { createCoreTools } from '../../apps/agent/tools/registry.mjs';
import { createTaskTools } from '../../apps/agent/tasks/tools.mjs';
import { RESEARCH_MEMORY_WRITE_PRINCIPAL } from '../../apps/agent/bridge/ports.mjs';
import { PUBLIC_TOOL_METADATA } from '../../apps/agent/tools/contracts.mjs';

function fixture(overrides = {}) {
  const calls = [], observed = [], admissions = [], controllerCalls = [];
  const context = { abortSignal: new AbortController().signal };
  const toolContext = createToolExecutionContext({ workspace_root: process.cwd(), session_id: 'session-fixture', operation_id: '42',
    principal: RESEARCH_MEMORY_WRITE_PRINCIPAL,
    allowed_authorities: [...new Set(['external_side_effect', ...Object.values(PUBLIC_TOOL_METADATA).map(m => m.authority)])],
    allowed_effects: [...new Set(['external_write', ...Object.values(PUBLIC_TOOL_METADATA).map(m => m.effect)])] });
  const bridge = { async execute_command(name, params) {
    calls.push({ name, params });
    if (name === 'research_create') return { node: { id: `node_${calls.length}`, goal: params.goal } };
    return { command: name, params };
  } };
  const tools = [...createCoreTools({ commandBridge: bridge }), ...createTaskTools(() => ({
    current: async () => null,
    update: async (params, id) => { controllerCalls.push(id); return null; },
  }))];
  const options = { tools, workspaceId: 'workspace-fixture', plugin: { id: 'example', digest: 'sha256:fixture' }, effect: 'external_write',
    api: { taskId: '42', callId: 'parent-call', coragent: toolContext }, context,
    beforeCall: async call => { admissions.push(call.name); },
    afterCall: async (name, response) => { observed.push({ name, response }); }, ...overrides };
  const scope = createCoreServices(options);
  return { ...scope, calls, observed, admissions, controllerCalls, options };
}

test('Core services use public schemas, trusted identity and independent stable operation keys', async () => {
  const f = fixture();
  assert.equal(f.service.version, 1);
  assert.equal(f.service.workspace.workspace_id, 'workspace-fixture');
  assert.ok(Object.isFrozen(f.service.workspace));
  assert.ok(f.service.commands.includes('task_update'));
  assert.ok(!f.service.commands.includes('research_observe'));
  const first = await f.service.call('research_create', { goal: 'First question' }, { key: 'first' });
  const cached = await f.service.call('research_create', { goal: 'First question' }, { key: 'first' });
  assert.deepEqual(first, cached);
  cached.details.result.node.goal = 'mutated';
  assert.equal((await f.service.call('research_create', { goal: 'First question' }, { key: 'first' })).details.result.node.goal, 'First question');
  await f.service.call('research_create', { goal: 'Second question' }, { key: 'second' });
  assert.equal(f.calls.length, 2);
  assert.notEqual(f.calls[0].params.request_id, f.calls[1].params.request_id);
  assert.equal(f.calls[0].params.session_id, 'session-fixture');
  assert.deepEqual(f.admissions, ['research_create', 'research_create']);
  assert.equal(f.observed.length, 2);
  const restored = fixture();
  await restored.service.call('research_create', { goal: 'First question' }, { key: 'first' });
  assert.equal(restored.calls[0].params.request_id, f.calls[0].params.request_id);
  const otherPlugin = fixture({ plugin: { id: 'other', digest: 'sha256:fixture' } });
  await otherPlugin.service.call('research_create', { goal: 'First question' }, { key: 'first' });
  assert.notEqual(otherPlugin.calls[0].params.request_id, f.calls[0].params.request_id);
  await Promise.all([f.close(), restored.close(), otherPlugin.close()]);
});

test('Core rejects hidden commands, forged fields, cross-workspace calls and changed call keys', async () => {
  const f = fixture();
  await assert.rejects(f.service.call('workspace_initialize', {}, { key: 'hidden' }), { code: 'plugin_core_command_unknown' });
  await assert.rejects(f.service.call('research_create', { goal: 'Question', session_id: 'forged' }, { key: 'forge' }), { code: 'plugin_core_arguments_invalid' });
  await assert.rejects(f.service.call('research_create', {}, { key: 'invalid' }), { code: 'plugin_core_arguments_invalid' });
  await assert.rejects(f.service.call('research_read', { root: '/another-workspace' }, { key: 'root' }), /root is controlled/);
  await assert.rejects(f.service.call('research_read', {}, {}), { code: 'plugin_core_key_invalid' });
  assert.equal(f.calls.length, 0);
  await f.service.call('research_read', {}, { key: 'same' });
  await assert.rejects(f.service.call('task_read', {}, { key: 'same' }), { code: 'plugin_core_key_conflict' });
  assert.equal(f.calls.length, 1);
  await f.close();
  await assert.rejects(f.service.call('research_read', {}, { key: 'late' }), { code: 'plugin_core_scope_closed' });
});

test('read-only plugins and denied authorities cannot write through Core', async () => {
  const f = fixture({ effect: 'read' });
  await assert.rejects(f.service.call('research_create', { goal: 'Question' }, { key: 'write' }), { code: 'plugin_core_read_only' });
  await f.service.call('task_read', {}, { key: 'read' });
  assert.equal(f.calls.length, 0);
  const base = fixture();
  const limited = fixture({ api: { ...base.options.api, coragent: createToolExecutionContext({
    ...base.options.api.coragent, allowed_authorities: ['external_side_effect'],
  }) } });
  await assert.rejects(limited.service.call('research_read', {}, { key: 'denied' }), { code: 'tool_authority_denied' });
  assert.equal(limited.calls.length, 0);
  assert.throws(() => fixture({ api: { ...base.options.api, coragent: { ...base.options.api.coragent } } }), { code: 'tool_context_missing' });
  await Promise.all([f.close(), base.close(), limited.close()]);
});

test('each Core call rechecks live task policy, retains typed failures and never retries unknown writes', async () => {
  let stopped = false;
  const f = fixture({ beforeCall: async () => {
    if (stopped) throw Object.assign(new Error('Task was stopped'), { code: 'task_paused', failure_class: 'authorization' });
  } });
  await f.service.call('research_create', { goal: 'First' }, { key: 'first' });
  stopped = true;
  await assert.rejects(f.service.call('research_create', { goal: 'Second' }, { key: 'second' }), { code: 'task_paused' });
  assert.equal(f.calls.length, 1);
  assert.equal(f.receipts().at(-1).envelope.error.failure_class, 'authorization');
  let count = 0;
  const uncertain = fixture({ tools: [{ ...f.options.tools.find(t => t.name === 'research_create'), execute: async () => {
    count++;
    throw Object.assign(new Error('Request result unknown'), { code: 'kernel_request_timeout', action_outcome: 'unknown', retry_safe: false });
  } }] });
  for (let i = 0; i < 2; i++) await assert.rejects(uncertain.service.call('research_create', { goal: 'Question' }, { key: 'write' }), error => {
    assert.equal(error.toolEnvelope.error.action_outcome, 'unknown');
    assert.equal(error.toolEnvelope.error.retryable, false);
    return true;
  });
  assert.equal(count, 1);
  await Promise.all([f.close(), uncertain.close()]);
});

test('Core calls serialize execution, freeze submitted arguments and reject work after cancellation', async () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const f = fixture({ beforeCall: async () => gate });
  const params = { goal: 'Original' };
  const first = f.service.call('research_create', params, { key: 'first' });
  const second = f.service.call('research_create', { goal: 'Second' }, { key: 'second' });
  params.goal = 'Changed';
  release();
  await Promise.all([first, second]);
  assert.deepEqual(f.calls.map(call => call.params.goal), ['Original', 'Second']);
  const controller = new AbortController();
  const cancelled = fixture({ context: { abortSignal: controller.signal } });
  controller.abort();
  await assert.rejects(cancelled.service.call('research_read', {}, { key: 'cancelled' }), { name: 'AbortError' });
  assert.equal(cancelled.calls.length, 0);
  await Promise.all([f.close(), cancelled.close()]);
});

test('Task operations have distinct receipt identities and retain controller validation errors', async () => {
  const f = fixture();
  await f.service.call('task_update', { action: 'set_research', expected_revision: 1,
    research: { entry_node_ids: [], focus_node_ids: [] } }, { key: 'first' });
  await f.service.call('task_update', { action: 'set_research', expected_revision: 2,
    research: { entry_node_ids: [], focus_node_ids: [] } }, { key: 'second' });
  assert.equal(f.controllerCalls.length, 2);
  assert.notEqual(f.controllerCalls[0], f.controllerCalls[1]);
  const rejected = fixture({ tools: createTaskTools(() => ({
    update: async () => { throw Object.assign(new Error('Stale task revision'), { code: 'task_revision_conflict' }); },
  })) });
  await assert.rejects(rejected.service.call('task_update', { action: 'set_research', expected_revision: 1,
    research: { entry_node_ids: [], focus_node_ids: [] } }, { key: 'stale' }), error => {
    assert.equal(error.toolEnvelope.error.code, 'task_revision_conflict');
    assert.equal(error.toolEnvelope.error.retryable, false);
    return true;
  });
  await Promise.all([f.close(), rejected.close()]);
});

test('Job submissions inherit task and execution binding through the existing adapter', async () => {
  const f = fixture();
  const requests = [];
  const binding = { user_task_id: 'task_1', execution_context: { fixture: 'host-only' } };
  const jobs = fixture({ tools: createCoreTools({
    commandBridge: { execute_command: async (name, params) => { requests.push({ name, params }); return { accepted: true, job_id: 'job_1' }; } },
    getTaskBinding: async () => binding,
  }) });
  await jobs.service.call('job_start', { node_id: 'node_1', command: ['fixture-command'] }, { key: 'submit' });
  assert.equal(requests.length, 1);
  assert.equal(requests[0].params.user_task_id, binding.user_task_id);
  assert.deepEqual(requests[0].params.execution_context, binding.execution_context);
  assert.equal(requests[0].params.session_id, 'session-fixture');
  assert.match(requests[0].params.request_id, /^42:plugin-core-/);
  await assert.rejects(jobs.service.call('job_start', { node_id: 'node_1', command: ['fixture-command'], user_task_id: 'task_2' },
    { key: 'forged' }), { code: 'plugin_core_arguments_invalid' });
  assert.equal(requests.length, 1);
  await Promise.all([f.close(), jobs.close()]);
});

test('Core strips branded context from beforeCall, blocks re-entrant hook calls, and keeps single receipt on afterCall failure', async () => {
  let seenHookApi;
  let reentrantError;
  let scope;
  scope = fixture({
    beforeCall: async (_call, hookApi) => {
      seenHookApi = hookApi;
      try {
        await scope.service.call('research_search', { kind: 'node' }, { key: 'reentrant' });
      } catch (error) {
        reentrantError = error;
      }
    },
    afterCall: async () => {
      throw Object.freeze(new Error('observer crashed'));
    },
  });
  await assert.rejects(
    scope.service.call('research_create', { goal: 'Write question' }, { key: 'write-1' }),
    error => error.action_outcome === 'executed' && error.failure_class === 'ambiguous',
  );
  assert.equal(seenHookApi.coragent, undefined);
  assert.equal(Object.isFrozen(seenHookApi), true);
  assert.equal(reentrantError?.code, 'plugin_core_scope_closed');
  // Exactly one failure receipt for write-1 (no contradictory success+failure duplicate).
  assert.equal(scope.receipts().filter(item => item.key === 'write-1').length, 1);
  assert.equal(scope.receipts()[0].envelope.ok, false);
  await scope.close();
});
