import { projectMonitorTask, projectMonitorContinuation } from "./projection.mjs";

const taskError = (code, message) => Object.assign(new Error(message), { code });

export function decodeRunCursor(value) {
  if (value === undefined) return undefined;
  let cursor;
  try { cursor = JSON.parse(Buffer.from(value, "base64url").toString("utf8")); }
  catch { throw taskError("invalid_cursor", "Invalid execution record cursor"); }
  if (!cursor || typeof cursor !== "object" || !Number.isSafeInteger(cursor.after) || cursor.after < 1
    || ![undefined, "ascending", "descending"].includes(cursor.order)) {
    throw taskError("invalid_cursor", "Invalid execution record cursor");
  }
  return cursor;
}

/** Shared query projections over Worker or read-only storage ports. */
export function createMonitorQueries({ controller, harness, conversation, queryKernel, workspaceId, sessionId, LiveDoc, UserTasks, RunIndex }) {
  const scopedJobs = async params => {
    const page = await queryKernel.execute_command("job_list", { session_id: sessionId,
      ...(params.user_task_id ? { user_task_id: params.user_task_id } : {}),
      ...(params.limit ? { limit: params.limit } : {}), ...(params.cursor ? { cursor: params.cursor } : {}) });
    return { items: page.jobs, next_cursor: page.next_cursor };
  };
  const requireJob = async jobId => {
    let cursor;
    do {
      const page = await scopedJobs({ limit: 100, cursor });
      const job = page.items.find(item => item.job_id === jobId);
      if (job) return job;
      cursor = page.next_cursor;
    } while (cursor);
    throw taskError("job_not_found", "Job is not owned by this session");
  };
  async function runs(params, context) {
    const index = await harness.snapshot(RunIndex, conversation.id, context);
    const items = (index?.runs || []).filter(run => !params.user_task_id || run.user_task_id === params.user_task_id).toReversed();
    const offset = params.cursor ? Number(params.cursor) : 0, limit = params.limit || 25;
    if (!Number.isSafeInteger(offset) || offset < 0) throw taskError("invalid_cursor", "Run cursor must be a nonnegative integer");
    return { items: await Promise.all(items.slice(offset, offset + limit).map(async run => {
      const record = await (await harness.submission(Number(run.run_id), context)).status(context);
      const origin = await controller.inputOrigin(record, context);
      return { run_id: run.run_id, user_task_id: run.user_task_id, state: record.status,
        producer: origin.producer, reason: origin.reason, generation_count: run.generation_ids.length };
    })), next_cursor: offset + limit < items.length ? String(offset + limit) : null };
  }
  const handlers = {
    "monitor/overview": async (params, context) => {
      const [task, live] = await Promise.all([controller.current(context, { includeExecution: false }), harness.snapshot(LiveDoc, conversation.id, context)]);
      const initialRecovery = task ? null : (await harness.snapshot(UserTasks, conversation.id, context))?.initial_recovery ?? null;
      const jobScope = task ? { user_task_id: task.user_task_id } : {};
      const counts = { running: 0, queued: 0, unknown: 0, total: 0 };
      const active = [], queued = new Set(["queued", "held", "submitted", "started", "created"]);
      let page = await scopedJobs({ ...jobScope, limit: 100 });
      do {
        for (const job of page.items) {
          counts.total += 1;
          if (job.state === "running") counts.running += 1;
          if (queued.has(job.state)) counts.queued += 1;
          if (job.state === "unknown") counts.unknown += 1;
          if ((job.state === "running" || queued.has(job.state) || job.state === "unknown") && active.length < 5) active.push({ job_id: job.job_id, state: job.state });
        }
        page = page.next_cursor ? await scopedJobs({ ...jobScope, limit: 100, cursor: page.next_cursor }) : null;
      } while (page);
      return { schema_version: "coragent-monitor/2", workspace_id: workspaceId, session_id: sessionId,
        task: projectMonitorTask(task),
        jobs: { scope: task ? "task" : "session", counts, active, active_omitted: counts.running + counts.queued + counts.unknown - active.length },
        execution: { state: live?.run ? "running" : "idle", run_id: live?.run ? String(live.run.inputs[0]) : null },
        continuation: projectMonitorContinuation(task, controller.health(), Date.now(), initialRecovery), updated_at: new Date().toISOString() };
    },
    "monitor/tasks": async (params, context) => {
      const page = await controller.list(context, { ...params, includeExecution: false });
      return { items: page.items.map(task => projectMonitorTask(task, { list: true })), next_cursor: page.next_cursor };
    },
    "monitor/task/read": async (params, context) => {
      const task = await controller.read(params, context);
      const research = await queryKernel.execute_command("research_read", {
        session_id: sessionId, ...task.research, limit: 16000,
      });
      const visibleJobs = new Set([...research.running_jobs, ...research.uncollected_jobs].map(job => job.job_id));
      const sessionJobIds = [];
      if (visibleJobs.size) {
        let cursor;
        do {
          const page = await scopedJobs({ limit: 100, cursor });
          sessionJobIds.push(...page.items.filter(job => visibleJobs.has(job.job_id)).map(job => job.job_id));
          cursor = page.next_cursor;
        } while (cursor);
      }
      return { task, research, session_job_ids: sessionJobIds };
    },
    "monitor/jobs": scopedJobs,
    "monitor/job/read": async params => ({ job: await requireJob(params.job_id) }),
    "monitor/runs": runs,
    "monitor/run/read": async (params, context) => {
      const index = await harness.snapshot(RunIndex, conversation.id, context);
      const run = index?.runs.find(item => item.run_id === params.run_id);
      if (!run) throw taskError("run_not_found", "Execution run does not exist in this session");
      const cursor = decodeRunCursor(params.cursor);
      const page = await conversation.commit(tx => tx.scanTasks({ conversationId: conversation.id }, params.limit || 25, cursor), context);
      const selected = page.items.filter(task => run.generation_ids.includes(task.id) || run.generation_ids.includes(task.owner));
      const items = await conversation.commit(async tx => Promise.all(selected.map(async task => {
        const entryId = task.state.outcome?.result?.entryId;
        const entry = entryId ? await tx.entry(entryId) : null;
        const toolResult = entry?.model?.find(message => message.role === "toolResult");
        const error = toolResult?.details?.envelope?.error;
        return { pi_task_id: String(task.id), kind: task.kind, state: task.state.status,
          outcome: task.state.outcome?.status || null, started_at: task.startedAt || null, ended_at: task.endedAt || null,
          tool_name: toolResult?.toolName || null, result_entry_id: entryId ? String(entryId) : null,
          error: error ? { code: error.code, failure_class: error.failure_class, retryable: error.retryable, action_outcome: error.action_outcome }
            : task.state.outcome?.status === "failed" ? { code: "pi_execution_failed" } : null };
      })), context);
      return { run: { run_id: run.run_id, user_task_id: run.user_task_id }, items, next_cursor: page.next ? Buffer.from(JSON.stringify(page.next)).toString("base64url") : null };
    },
    "monitor/health": async () => ({ task_controller: controller.health() }),
  };
  return { handlers, requireJob };
}
