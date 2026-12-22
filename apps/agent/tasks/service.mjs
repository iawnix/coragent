import { rpcErrorFields } from "../transport/rpc-error.mjs";
import { defineDoc } from "@earendil-works/pi-durable";
import { UserTasks, taskError } from "./controller.mjs";
import { createMonitorQueries } from "./monitor-queries.mjs";
export { MONITOR_SERVICE_ID } from "../contracts/monitor.mjs";

// References only: Pi remains authoritative for every execution status.
export const RunIndex = defineDoc({ kind: "coragent.run-index", version: 1, scope: "conversation",
  history: "latest", fork: "initial", checkpointWhen: () => false, initial: () => ({ runs: [] }) });
export async function recordRun({ conversation, api, inputIds, userTaskId, context }) {
  if (!inputIds.length) return;
  await conversation.commit(async tx => {
    const index = await tx.doc(RunIndex, conversation.id);
    const runId = String(inputIds[0]);
    let run = index.runs.find(item => item.run_id === runId);
    if (!run) {
      // Insertion copies into the durable draft. Populate the first generation
      // before pushing; mutating the detached source object would lose its ID.
      index.runs.push({ run_id: runId, user_task_id: userTaskId, input_ids: inputIds, generation_ids: [api.taskId] });
      return;
    }
    if (userTaskId && !run.user_task_id) run.user_task_id = userTaskId;
    if (!run.generation_ids.includes(api.taskId)) run.generation_ids.push(api.taskId);
  }, context);
}

export function createMonitorService(options) {
  const { controller, workspaceId, sessionId } = options;
  const { handlers, requireJob } = createMonitorQueries({ ...options, UserTasks, RunIndex });
  Object.assign(handlers, {
    ...Object.fromEntries(["pause", "resume", "cancel"].map(action => [`monitor/task/${action}`,
      (params, context) => controller.control({ ...params, action }, context)])),
    "monitor/job/cancel": async (params, context) => { await requireJob(params.job_id); return controller.cancelJob(params, context); },
  });
  return { async handle({ method, params = {} }, context) {
    try {
      if (!handlers[method]) throw taskError("method_not_found", "Unknown Monitor method");
      if (params.workspace_id !== undefined && params.workspace_id !== workspaceId || params.session_id !== undefined && params.session_id !== sessionId) {
        throw taskError("monitor_scope_mismatch", "Monitor request belongs to another workspace or session");
      }
      return { result: await handlers[method](params, context), error: null };
    } catch (error) { return { result: null, error: rpcErrorFields(error, "monitor_failed") }; }
  } };
}
