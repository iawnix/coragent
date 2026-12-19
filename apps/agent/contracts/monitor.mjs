import limits from "../../../contracts/monitor/jobs/limits.json" with { type: "json" };

export const JOB_EVENT_IDS_LIMIT = limits.max_event_ids;

/** Canonical Monitor methods shared by Host transports and clients. */
export const MONITOR_METHODS = Object.freeze([
  "monitor/overview", "monitor/overview-batch", "monitor/tasks", "monitor/task/read", "monitor/task/pause",
  "monitor/task/resume", "monitor/task/cancel", "monitor/jobs", "monitor/job/read",
  "monitor/job/cancel", "monitor/runs", "monitor/run/read", "monitor/health",
]);

/** Host-only operator methods; these are audited control-plane actions. */
export const MONITOR_OPERATOR_METHODS = Object.freeze(["monitor/job/settle-orphan"]);

export const SESSION_MONITOR_METHODS = Object.freeze(
  MONITOR_METHODS.filter(method => method !== "monitor/overview-batch"),
);

export const MONITOR_MUTATIONS = Object.freeze([
  "monitor/task/pause", "monitor/task/resume", "monitor/task/cancel", "monitor/job/cancel",
]);

export const MONITOR_SERVICE_ID = "coragent.monitor";
