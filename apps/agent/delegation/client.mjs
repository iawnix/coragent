import { createHash } from "node:crypto";
import { is_workspace_id } from "../contracts/workspace-id.mjs";

export const DELEGATION_SCHEMA = "coragent-delegation/1";
const OPERATIONS = new Set(["submit", "status", "reply", "result", "cancel", "list"]);
const ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/u;
const hash = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const fail = (code, message) => Object.assign(new Error(message), { code });

function identifier(value, name) {
  if (typeof value !== "string" || !ID.test(value)) throw fail("invalid_request", `${name} must be 1–128 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit`);
}

export function delegationHandle(workspaceId, requestId) {
  if (!is_workspace_id(workspaceId)) throw fail("invalid_request", "workspace_id must be 1–80 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit");
  identifier(requestId, "request_id");
  return { workspace_id: workspaceId, request_id: requestId, session_id: `agent-${hash([workspaceId, requestId])}` };
}

export function validateDelegationRequest(operation, params) {
  if (!OPERATIONS.has(operation)) throw fail("invalid_request", "Expected submit, status, reply, result, cancel or list");
  if (!params || typeof params !== "object" || Array.isArray(params)) throw fail("invalid_request", "params must be an object");
  const allowed = new Set(operation === "list" ? ["workspace_ids", "states", "include_usage", "limit", "cursor"] : ["workspace_id", "request_id"]);
  const extra = {
    submit: ["text"], reply: ["text", "message_id"],
    status: ["message_id", "limit", "cursor"],
    result: ["message_id", "task_id", "limit", "after_entry", "cursor"],
    cancel: ["message_id", "task_id", "expected_revision", "jobs"],
    list: [],
  };
  for (const key of extra[operation]) allowed.add(key);
  for (const key of Object.keys(params)) if (!allowed.has(key)) throw fail("invalid_request", `Unsupported ${operation} parameter: ${key}`);
  if (operation === "list") {
    if (params.workspace_ids !== undefined && (!Array.isArray(params.workspace_ids) || params.workspace_ids.some(value => !is_workspace_id(value)))) {
      throw fail("invalid_request", "workspace_ids must contain valid workspace IDs");
    }
    if (params.states !== undefined && (!Array.isArray(params.states) || params.states.length === 0
      || params.states.some(value => !["none", "active", "waiting", "completing", "paused", "blocked", "completed", "partial", "cancelled", "attention_required"].includes(value)))) {
      throw fail("invalid_request", "states must contain valid task states");
    }
    if (params.include_usage !== undefined && typeof params.include_usage !== "boolean") throw fail("invalid_request", "include_usage must be boolean");
    if (params.limit !== undefined && (!Number.isSafeInteger(params.limit) || params.limit < 1 || params.limit > 100)) throw fail("invalid_request", "limit must be 1–100");
    if (params.cursor !== undefined && (typeof params.cursor !== "string" || !params.cursor)) throw fail("invalid_request", "cursor must be nonempty text");
    return null;
  }
  const handle = delegationHandle(params.workspace_id, params.request_id);
  if (["submit", "reply"].includes(operation) && (typeof params.text !== "string" || !params.text.trim() || params.text.length > 1_000_000)) {
    throw fail("invalid_request", "text must contain 1–1,000,000 characters");
  }
  if (["reply", "cancel"].includes(operation) || params.message_id !== undefined) identifier(params.message_id, "message_id");
  if (operation === "cancel" || params.task_id !== undefined) {
    // Task IDs use the Host's wider identity alphabet.
    if (typeof params.task_id !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/u.test(params.task_id)) throw fail("invalid_request", "task_id is invalid");
  }
  if (params.limit !== undefined && (!Number.isSafeInteger(params.limit) || params.limit < 1 || params.limit > 100)) throw fail("invalid_request", "limit must be 1–100");
  if (params.cursor !== undefined && (typeof params.cursor !== "string" || !params.cursor)) throw fail("invalid_request", "cursor must be nonempty text");
  if (params.after_entry !== undefined && (!Number.isSafeInteger(params.after_entry) || params.after_entry < 0)) throw fail("invalid_request", "after_entry must be a nonnegative integer");
  if (operation === "cancel") {
    if (!Number.isSafeInteger(params.expected_revision) || params.expected_revision < 1) throw fail("invalid_request", "expected_revision must be a positive integer from status/result");
    if (!["keep", "cancel"].includes(params.jobs)) throw fail("invalid_request", "jobs must explicitly be keep or cancel");
  }
  return handle;
}

/** Stateless adapter: Host/Pi remain the sole owners of receipts and task state. */
export function createDelegationClient(request) {
  return {
    async execute(operation, params) {
      if (operation === "list") {
        validateDelegationRequest(operation, params);
        return { ...(await request("monitor/overview-batch", {
          ...(params.workspace_ids?.length ? { workspace_ids: params.workspace_ids } : {}),
          ...(params.states?.length ? { states: params.states } : {}),
          ...(params.include_usage ? { include_usage: true } : {}),
          ...(params.limit === undefined ? {} : { limit: params.limit }),
          ...(params.cursor === undefined ? {} : { cursor: params.cursor }),
        })), schema_version: DELEGATION_SCHEMA, ok: true, operation };
      }
      const handle = validateDelegationRequest(operation, params);
      const scope = { workspace_id: handle.workspace_id, session_id: handle.session_id };
      const inputId = params.message_id === undefined ? "agent-submit" : `agent-reply-${hash(params.message_id)}`;
      const inputStatus = id => request("input/status", { ...scope, client_message_id: id });
      let result;
      if (operation === "submit") {
        // Check workspace catalog first so an earlier uncertain create receipt
        // cannot poison unrelated delegations, and existing workspaces avoid
        // redundant initializer calls.
        const { workspaces } = await request("workspace/list", {});
        if (!workspaces.some(ws => ws.workspace_id === handle.workspace_id)) {
          try {
            await request("workspace/create", { workspace_id: handle.workspace_id, request_id: `agent-workspace-${hash(scope)}` });
          } catch (error) {
            if (!["workspace_exists", "request_uncertain"].includes(error.code)) throw error;
            const currentWorkspaces = await request("workspace/list", {});
            if (!currentWorkspaces.workspaces.some(ws => ws.workspace_id === handle.workspace_id)) throw error;
          }
        }
        // A deterministic session also reconciles uncertain create outcomes. Read
        // the catalog first; never create a replacement session on retry.
        const { sessions } = await request("session/list", { workspace_id: handle.workspace_id });
        if (!sessions.some(session => session.session_id === handle.session_id)) {
          try {
            await request("session/create", { ...scope, request_id: `agent-create-${hash(scope)}` });
          } catch (error) {
            // Another caller may have created this same session concurrently.
            // Reconcile only existence/uncertainty; never swallow other errors.
            if (!["session_exists", "request_uncertain"].includes(error.code)) throw error;
            const current = await request("session/list", { workspace_id: handle.workspace_id });
            if (!current.sessions.some(session => session.session_id === handle.session_id)) throw error;
          }
        }
      }
      if (operation === "submit" || operation === "reply") {
        if (operation === "reply" && !(await inputStatus("agent-submit")).accepted) throw fail("delegation_not_submitted", "Retry the original submit before replying");
        // Pi's durable input admission verifies both identity AND content. Do
        // not recover a lost send by accepting a receipt for different text.
        const input = await request("input/send", { ...scope, request_id: inputId, client_message_id: inputId,
          text: params.text, source: "user", mode: "follow_up" });
        if (!input.accepted) throw fail(input.error?.code || "input_rejected", input.error?.message || "Input rejected");
        result = { input };
      } else if (operation === "status") {
        const input = await inputStatus(inputId);
        const overview = await request("monitor/overview", scope);
        const tasks = await request("monitor/tasks", { ...scope, limit: params.limit ?? 50, ...(params.cursor ? { cursor: params.cursor } : {}) });
        result = { input, overview, tasks };
      } else if (operation === "result") {
        const input = await inputStatus(inputId);
        const detail = params.task_id ? await request("monitor/task/read", { ...scope, user_task_id: params.task_id }) : null;
        const page = await request("session/query", { ...scope, query: "messages",
          args: { after_entry: params.after_entry ?? 0, limit: params.limit ?? 50,
            ...(params.cursor ? { cursor: params.cursor } : {}) } });
        result = { input, task: detail?.task ?? null, research: detail?.research ?? null,
          session_job_ids: detail?.session_job_ids ?? [],
          ...page,
          task_finished: detail ? ["completed", "partial", "cancelled"].includes(detail.task.state) : null,
          task_succeeded: detail ? detail.task.state === "completed" : null };
      } else {
        result = await request("monitor/task/cancel", { ...scope, user_task_id: params.task_id,
          request_id: `agent-cancel-${hash(params.message_id)}`, expected_revision: params.expected_revision, jobs: params.jobs });
      }
      return { ...result, schema_version: DELEGATION_SCHEMA, ok: true, operation, handle };
    },
  };
}
