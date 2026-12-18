import { workflowPolicy, executionAcceptance } from "./workflow-policy.mjs";

export const jobFinished = new Set(["succeeded", "failed", "timed_out", "cancelled", "collected", "unknown"]);

/** Validate the same persisted task before either Worker or Host projects it. */
export function taskRecord(task) {
  if (task && task.schema_version !== "coragent-user-task/7") {
    throw Object.assign(new Error("User tasks require coragent-user-task/7"), { code: "task_schema_unsupported" });
  }
  if (task) workflowPolicy(task);
  for (const item of task?.execution_plan?.items || []) executionAcceptance(item.acceptance);
  return task;
}
