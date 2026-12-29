import { workflowPolicy, executionAcceptance } from "./workflow-policy.mjs";

export const jobFinished = new Set(["succeeded", "failed", "timed_out", "cancelled", "collected"]);

// Give Monitor a full observation backoff window before asking the Agent to
// investigate a lost status. A missing submission receipt needs reconciliation
// immediately. Neither condition is evidence that the remote process finished.
const observationGraceMs = 5 * 60_000;

/** Shared by live reconciliation, event admission and the read-only Host. */
export function jobWaitDecision(task, jobs, now = Date.now()) {
  const { mode, job_ids: ids } = task.wait;
  const finished = id => jobFinished.has(jobs.get(id)?.state);
  if (mode === "any" ? ids.some(finished) : ids.every(finished)) return { ready: true };

  const recoveries = [];
  let pendingGrace = false;
  for (const id of ids) {
    const job = jobs.get(id);
    if (job?.state !== "unknown") continue;
    // Older records acquire a gap on the next Monitor observation.
    const gap = job.observation_gap;
    const since = Date.parse(gap?.since);
    if (!Number.isFinite(since) || task.wait_recoveries?.[id] === gap.since) continue;
    if (gap.receipt_missing || now - since >= observationGraceMs) {
      recoveries.push([id, gap.since]);
    } else {
      pendingGrace = true;
    }
  }
  // Interrupt a wait to repair the observation, never to report completion.
  if (recoveries.length) return { ready: true, recoveries: Object.fromEntries(recoveries) };
  return { ready: false, pendingGrace };
}

/** Validate the same persisted task before either Worker or Host projects it. */
export function taskRecord(task) {
  if (task && task.schema_version !== "coragent-user-task/7") {
    throw Object.assign(new Error("User tasks require coragent-user-task/7"), { code: "task_schema_unsupported" });
  }
  if (task) workflowPolicy(task);
  for (const item of task?.execution_plan?.items || []) executionAcceptance(item.acceptance);
  return task;
}
