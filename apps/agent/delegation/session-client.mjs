import { is_workspace_id } from "../contracts/workspace-id.mjs";

export const SESSION_CLI_SCHEMA = "coragent-session-cli/1";
const fields = new Map([
  ["status", []],
  ["receipt", ["message_id"]],
  ["send", ["message_id", "text"]],
  ["interrupt", ["turn_id", "request_id"]],
]);
const fail = (code, message) => Object.assign(new Error(message), { code });

export function validateSessionRequest(operation, params) {
  const extra = fields.get(operation);
  if (!extra) throw fail("invalid_request", "Expected session status, send, receipt or interrupt");
  const allowed = ["workspace_id", "session_id", ...extra];
  if (Object.keys(params).some(key => !allowed.includes(key))) throw fail("invalid_request", "Unexpected session option");
  if (!is_workspace_id(params.workspace_id)) throw fail("invalid_request", "Invalid workspace ID");
  for (const key of ["session_id", ...extra]) {
    const value = params[key];
    if (key === "text") {
      if (typeof value !== "string" || !value.trim() || value.length > 1_000_000) throw fail("invalid_request", "Supply 1–1,000,000 characters of message text");
    } else if (typeof value !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/u.test(value)) {
      throw fail("invalid_request", `Invalid ${key}`);
    }
  }
}

export async function executeSession(request, operation, params) {
  const { workspace_id, session_id } = params;
  const scope = { workspace_id, session_id };
  const envelope = { schema_version: SESSION_CLI_SCHEMA, ok: true, operation, ...scope };
  if (operation === "status") {
    const { sessions } = await request("session/list", { workspace_id });
    const row = sessions.find(session => session.workspace_id === workspace_id && session.session_id === session_id);
    if (!row) throw fail("session_not_found", "Session is not present in this workspace");
    return { ...envelope, online: row.online, hibernated: row.hibernated, is_streaming: row.is_streaming, turn_id: row.turn_id ?? null };
  }
  if (operation === "receipt") {
    const receipt = await request("input/status", { ...scope, client_message_id: params.message_id });
    return { ...envelope, receipt };
  }
  let receipt;
  if (operation === "send") {
    receipt = await request("input/send", { ...scope, client_message_id: params.message_id,
      request_id: params.message_id, text: params.text, source: "user", mode: "follow_up" });
  } else if (operation === "interrupt") {
    receipt = await request("turn/interrupt", { ...scope, turn_id: params.turn_id, request_id: params.request_id });
  } else {
    throw fail("invalid_request", "Unknown session operation");
  }
  if (receipt.accepted !== true) throw fail(receipt.error?.code || "request_rejected", receipt.error?.message || "Host did not accept the request");
  return { ...envelope, receipt };
}
