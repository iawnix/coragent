import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { FLEET_TASK_STATES, MONITOR_MUTATIONS } from "../../contracts/monitor.mjs";
import { protocolError } from "../../transport/host-client.mjs";
import { validateId, validateWorkspaceId } from "../validation.mjs";

/** Queries project durable state without waking a Worker; mutations and their
 * receipts remain owned by the SessionWorker. */
export function createHostMonitor({ sessionBackend, workspace, workspaceCatalog, stateRoot }) {
  return async function handle(method, params) {
    if (method === "monitor/job/settle-orphan") {
      const allowed = new Set(["workspace_id", "job_id", "request_id", "reason"]);
      if (Object.keys(params).some(key => !allowed.has(key))) throw protocolError("invalid_params", "Unsupported Operator parameter");
      validateWorkspaceId(params.workspace_id, "workspace_id");
      if (typeof params.job_id !== "string" || !/^job_[1-9][0-9]*$/u.test(params.job_id)) {
        throw protocolError("invalid_identifier", "job_id must match job_<n>");
      }
      validateId(params.request_id, "request_id");
      if (typeof params.reason !== "string" || !params.reason.trim() || params.reason.length > 4000) {
        throw protocolError("invalid_params", "reason must contain 1–4000 non-whitespace characters");
      }
      if (typeof workspaceCatalog?.settleOrphan !== "function") {
        throw protocolError("method_not_found", "Operator orphan settlement is unavailable");
      }
      return workspaceCatalog.settleOrphan(params.workspace_id, {
        job_id: params.job_id, request_id: params.request_id, reason: params.reason,
      });
    }
    if (method === "monitor/overview-batch") {
      const allowed = new Set(["workspace_ids", "states", "include_usage", "limit", "cursor"]);
      if (Object.keys(params).some(key => !allowed.has(key))) {
        throw protocolError("invalid_params", "Unsupported Monitor parameter");
      }
      if (params.workspace_ids !== undefined) {
        if (!Array.isArray(params.workspace_ids)) {
          throw protocolError("invalid_params", "workspace_ids must be an array");
        }
        for (const id of params.workspace_ids) validateWorkspaceId(id, "workspace_id");
      }
      if (params.states !== undefined) {
        if (!Array.isArray(params.states) || params.states.length === 0 || params.states.some(state => !FLEET_TASK_STATES.includes(state))) {
          throw protocolError("invalid_params", `states must be a non-empty array of: ${FLEET_TASK_STATES.join(", ")}`);
        }
      }
      if (params.include_usage !== undefined && typeof params.include_usage !== "boolean") {
        throw protocolError("invalid_params", "include_usage must be a boolean");
      }
      if (params.limit !== undefined && (!Number.isSafeInteger(params.limit) || params.limit < 1 || params.limit > 100)) {
        throw protocolError("invalid_params", "limit must be an integer between 1 and 100");
      }
      if (params.cursor !== undefined && (typeof params.cursor !== "string" || !params.cursor)) {
        throw protocolError("invalid_params", "cursor must be a non-empty string");
      }
      const batchParams = {
        ...(params.workspace_ids === undefined ? {} : { workspaceIds: params.workspace_ids }),
        ...(params.states === undefined ? {} : { states: params.states }),
        ...(params.include_usage === true ? { includeUsage: true } : {}),
        ...(params.limit === undefined ? {} : { limit: params.limit }),
        ...(params.cursor === undefined ? {} : { cursor: params.cursor }),
      };
      const [batch, worker, supervisor] = await Promise.all([
        sessionBackend.overviewBatch(batchParams),
        readHealth(join(stateRoot, "job-manager-health.json")),
        readHealth(join(stateRoot, "job-manager-supervisor.json")),
      ]);
      return { ...batch, host_worker_health: worker, supervisor_health: supervisor };
    }
    await workspace(params.workspace_id);
    validateId(params.session_id, "session_id");
    const allowed = new Set(["workspace_id", "session_id"]);
    if (["monitor/tasks", "monitor/jobs", "monitor/runs", "monitor/run/read"].includes(method)) {
      allowed.add("limit");
      allowed.add("cursor");
      if (params.limit !== undefined && (!Number.isSafeInteger(params.limit) || params.limit < 1 || params.limit > 100)) {
        throw protocolError("invalid_params", "limit must be an integer between 1 and 100");
      }
      if (params.cursor !== undefined && (typeof params.cursor !== "string" || !params.cursor)) {
        throw protocolError("invalid_params", "cursor must be a non-empty string");
      }
    }
    if (method.startsWith("monitor/task/") || ["monitor/jobs", "monitor/runs"].includes(method)) {
      allowed.add("user_task_id");
      if (method.startsWith("monitor/task/") || params.user_task_id !== undefined) validateId(params.user_task_id, "user_task_id");
    }
    if (method.startsWith("monitor/job/")) {
      allowed.add("job_id");
      validateId(params.job_id, "job_id");
    }
    if (method === "monitor/run/read") {
      allowed.add("run_id");
      validateId(params.run_id, "run_id");
    }
    if (MONITOR_MUTATIONS.includes(method)) {
      allowed.add("request_id");
      validateId(params.request_id, "request_id");
      if (method.startsWith("monitor/task/")) {
        allowed.add("expected_revision");
        if (!Number.isSafeInteger(params.expected_revision) || params.expected_revision < 1) {
          throw protocolError("invalid_params", "expected_revision must be a positive integer");
        }
      }
    }
    if (method === "monitor/task/cancel") {
      allowed.add("jobs");
      if (!["keep", "cancel"].includes(params.jobs)) throw protocolError("invalid_params", "Task cancellation requires jobs: keep or cancel");
    }
    if (Object.keys(params).some(key => !allowed.has(key))) throw protocolError("invalid_params", "Unsupported Monitor parameter");
    const result = await sessionBackend.monitor(method, params);
    if (method !== "monitor/health") return result;
    const [worker, supervisor] = await Promise.all([
      readHealth(join(stateRoot, "job-manager-health.json")),
      readHealth(join(stateRoot, "job-manager-supervisor.json")),
    ]);
    return { ...result, host_worker_health: worker, supervisor_health: supervisor };
  };
}

async function readHealth(path) {
  try { return JSON.parse(await readFile(path, "utf8")); }
  catch (error) { if (error.code === "ENOENT") return null; throw error; }
}
