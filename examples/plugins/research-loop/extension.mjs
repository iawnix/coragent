import { verifyIntegral } from './verify.mjs';
import { readFile } from 'node:fs/promises';

const TITLE = 'Midpoint integration recovery example';
const OBJECTIVE = 'Integrate x² on [0,1] at 32, 64 and 128 intervals; verify second-order convergence and retain the evidence.';
const CRITERIA = [{ id: 'convergence', description: 'Collected numerical outputs agree with the analytic midpoint error and show a factor-four error reduction.' }];
const CONCLUSION = 'Midpoint integration of x² on [0,1] agrees with 1/3 - 1/(12 n²) at n=32,64,128; doubling n reduces the error by four.';
const response = result => ({ content: [{ type: 'text', text: JSON.stringify(result) }], details: { result } });
const ensure = (ok, message) => { if (!ok) throw new Error(message); };

export default host => {
  ensure(host.coreApiVersion === 1, 'This example requires Core services v1');
  const invoke = core => async (command, args, key) => (await core.call(command, args, { key })).details.result;
  function checkTask(task, id) {
    ensure(task && (!id || task.user_task_id === id) && task.title === TITLE && task.objective === OBJECTIVE
      && task.requirements_revision === 1 && task.criteria?.length === 1
      && task.criteria[0].id === CRITERIA[0].id && task.criteria[0].description === CRITERIA[0].description,
    'This tool only handles its unchanged midpoint example task; inspect the current task before continuing');
    ensure(['active', 'waiting'].includes(task.state), 'The example task is stopped or already completing; read its status and deliver the existing result');
  }
  async function readNode(call, task) {
    const ids = task.research?.entry_node_ids;
    ensure(ids?.length === 1, 'Expected one existing research Node; inspect task_read before continuing');
    const read = await call('research_read', { ref: ids[0] }, 'node');
    ensure(read.node?.title === TITLE && read.node.goal === OBJECTIVE && !read.content_omitted && read.next_offset === null,
      'Read the complete original experiment Node before continuing');
    return read.node;
  }
  async function submit(call, task, node) {
    ensure(node.subjects?.program, 'The experiment must retain its immutable program Artifact');
    const program = await call('artifact_read', { artifact_id: node.subjects.program }, 'program');
    ensure(program.next_offset === null && program.content === await readFile(host.resource('integrate.mjs'), 'utf8'),
      'The retained program differs from this plugin revision; inspect it before submitting');
    // This is a business request identity, stable across distinct plugin calls
    // and Worker restarts. Core returns its stored receipt without dispatching again.
    const job = await call('job_start', {
      request_id: `midpoint-v1:${task.user_task_id}:${node.id}`, node_id: node.id,
      command: [process.execPath, 'integrate.mjs'],
      inputs: [{ source: program.location, destination: 'integrate.mjs', sha256: program.sha256.replace(/^sha256:/, '') }],
      input_artifact_ids: [program.artifact_id],
      outputs: [{ path: 'integral.json', required: true, min_bytes: 1 }, { path: 'executions.txt', required: true, min_bytes: 1 }],
      timeout_seconds: 30,
    }, 'job');
    ensure(job.job_id && !job.state && job.accepted !== false, 'Job submission is unresolved or rejected; inspect job_status/job_reconcile without changing the request identity');
    return job;
  }
  async function wait(call, job) {
    const task = await call('task_read', {}, 'wait-task');
    await call('task_update', { action: 'wait', expected_revision: task.revision,
      wait: { job_ids: [job.job_id], mode: 'all' },
      next_action: 'Call the research-loop finish tool with this user_task_id; collect the existing Job and verify its output.' }, 'wait');
    return response({ phase: 'waiting', user_task_id: task.user_task_id, job_id: job.job_id,
      next: 'Finish this turn. Task Controller will resume after the Job changes.' });
  }
  return {
    sections: [host.pi.section('workflow', () =>
      'For the explicitly requested local midpoint integration example: call start with actual user submission IDs; then finish with the returned user_task_id. '
      + 'On waiting, finish the turn and let Task Controller resume. After Worker interruption, start can recover an existing unchanged example task; '
      + 'finish recollects the original Job. After completion_proposed, deliver the finding and evidence references to the user. '
      + 'These tools are specific to this example, not general task replacements.')],
    tools: [{
      name: 'start', description: 'Start or recover the local midpoint integration example',
      parameters: { type: 'object', properties: { source_submission_ids: { type: 'array', minItems: 1,
        uniqueItems: true, items: { type: 'string', pattern: '^[1-9][0-9]*$' } } }, required: ['source_submission_ids'], additionalProperties: false },
      metadata: { effect: 'external_write' },
      async execute(args, api) {
        const call = invoke(api.coragent.core);
        let task = await call('task_read', {}, 'task');
        if (!task) task = await call('task_begin', { title: TITLE, objective: OBJECTIVE,
          source_submission_ids: args.source_submission_ids, criteria: CRITERIA,
          next_action: 'Record the experiment plan and submit the local midpoint integration Job.' }, 'begin');
        checkTask(task);
        ensure(args.source_submission_ids.every(id => task.sources?.some(source => source.submission_id === id)),
          'Use the original task source IDs; changed requirements need explicit review');
        if (!task.execution_selection) task = await call('task_update', {
          action: 'bind_execution', expected_revision: task.revision,
        }, 'bind');
        const platforms = await call('job_platforms', {}, 'platforms');
        ensure(platforms.platforms[task.execution_target.platform]?.transport === 'local',
          'This example requires a configured local execution target with access to the current Node executable');
        if (!task.research?.entry_node_ids.length) {
          await call('research_read', {}, 'memory');
          const program = await call('artifact_create', { name: 'integrate.mjs', media_type: 'text/javascript',
            content: await readFile(host.resource('integrate.mjs'), 'utf8') }, 'retain-program');
          await call('research_create', { title: TITLE, goal: OBJECTIVE, source_submission_ids: args.source_submission_ids,
            input_refs: [program.artifact_id], subjects: { program: program.artifact_id },
            plan: 'Run one local Job on three fixed grids. Collect integral.json and executions.txt. Independently check the exact error 1/(12 n²) and convergence ratios, publish the finding, then submit a scoped task assessment.' }, 'create');
          task = await call('task_read', {}, 'bound-task');
        }
        const node = await readNode(call, task);
        const job = await submit(call, task, node);
        const status = await call('job_status', { job_id: job.job_id }, 'status');
        if (['created', 'submitted', 'queued', 'held', 'running'].includes(status.state)) return wait(call, job);
        ensure(status.state === 'succeeded', 'The existing Job did not succeed; inspect it before continuing');
        return response({ phase: 'submitted', user_task_id: task.user_task_id, node_id: node.id, job_id: job.job_id,
          next: 'Call finish to collect and validate this existing Job.' });
      },
    }, {
      name: 'finish', description: 'Collect and verify the existing midpoint integration example',
      parameters: { type: 'object', properties: { user_task_id: { type: 'string', pattern: '^task_[1-9][0-9]*$' } },
        required: ['user_task_id'], additionalProperties: false },
      metadata: { effect: 'external_write' },
      async execute(args, api) {
        const core = api.coragent.core, call = invoke(core);
        let task = await call('task_read', {}, 'task');
        checkTask(task, args.user_task_id);
        const node = await readNode(call, task);
        const job = await submit(call, task, node);
        const status = await call('job_status', { job_id: job.job_id }, 'status');
        if (['created', 'submitted', 'queued', 'held', 'running'].includes(status.state)) return wait(call, job);
        ensure(status.state === 'succeeded', 'The existing Job did not succeed; do not publish a successful finding');
        const collected = await call('job_collect', { job_id: job.job_id }, 'collect');
        ensure(collected.status.state === 'succeeded' && collected.output_validation.complete
          && collected.result_receipt.collection_state === 'complete', 'The existing Job has incomplete output evidence');
        const output = collected.artifacts.find(artifact => /(?:^|\/)integral\.json$/.test(artifact.provenance.source_path));
        ensure(output?.provenance.job_id === job.job_id, 'Missing numerical output with the original Job provenance');
        const artifact = await call('artifact_read', { artifact_id: output.artifact_id }, 'output');
        ensure(artifact.next_offset === null, 'Numerical output must be read completely');
        const verification = verifyIntegral(JSON.parse(artifact.content));
        let result;
        if (node.assessment_ref) {
          const existing = await call('research_read', { ref: node.assessment_ref }, 'existing-result');
          result = existing.result;
          ensure(result?.conclusion === CONCLUSION && result.inputs.includes(output.artifact_id),
            'The current research assessment differs; review it instead of overwriting it');
        } else {
          result = (await call('research_result', { node_id: node.id, conclusion: CONCLUSION,
            summary: 'Verified second-order midpoint convergence', observation: JSON.stringify(verification),
            limitations: 'A deterministic numerical example on one polynomial; not evidence of general autonomous research quality.',
            inputs: [output.artifact_id], evidence_refs: [job.job_id, collected.result_receipt.receipt_id],
            files: [{ name: 'integral.json', artifact_ref: output.artifact_id }], as_assessment: true }, 'publish')).result;
        }
        task = await call('task_read', {}, 'completion-task');
        checkTask(task, args.user_task_id);
        const evidence = [output.artifact_id, result.id];
        const assessment = await call('artifact_create', { name: 'midpoint-assessment.json', media_type: 'application/json',
          content: JSON.stringify({ schema_version: 'task-assessment/1', workspace_id: core.workspace.workspace_id,
            user_task_id: task.user_task_id, requirements_revision: task.requirements_revision, criterion_id: 'convergence',
            status: 'met', reason: 'Independent analytic checks passed on the collected original Job output.', conflicts: [],
            checks: [{ method: 'programmatic', status: 'met', reason: 'All three errors equal 1/(12 n²) within 1e-12 and both ratios equal four within 1e-6.',
              evidence_refs: evidence }] }) }, 'assessment');
        // Recording the new Artifact advances Task progress and its revision.
        task = await call('task_read', {}, 'proposal-task');
        checkTask(task, args.user_task_id);
        await call('task_update', { action: 'propose_completion', expected_revision: task.revision, completion_outcome: 'full',
          completion: [{ criterion_id: 'convergence', status: 'met', evidence_refs: evidence, assessment_ref: assessment.artifact_id }] }, 'complete');
        return response({ phase: 'completion_proposed', user_task_id: task.user_task_id, node_id: node.id, job_id: job.job_id,
          result_id: result.id, artifact_id: output.artifact_id, assessment_ref: assessment.artifact_id, verification,
          next: 'Deliver the finding, limitation and evidence references. Task Controller closes the task after the final response is recorded.' });
      },
    }],
  };
};
