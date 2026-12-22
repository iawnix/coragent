import { protocolError } from "../transport/host-client.mjs";
import { is_workspace_id } from "../contracts/workspace-id.mjs";
const IDENTIFIER = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/u;

export function validateId(value, label) {
  if (typeof value !== "string" || !IDENTIFIER.test(value)) throw protocolError("invalid_identifier", `${label} is invalid`);
}

export function validateWorkspaceId(value, label = "workspace_id") {
  if (!is_workspace_id(value)) throw protocolError("invalid_identifier", `${label} is invalid`);
}

export function cleanRequest(params) { const { request_id, ...value } = params; return value; }

export function validateFields(params, allowed) {
  for (const key of Object.keys(params)) {
    if (!allowed.includes(key)) throw protocolError("invalid_params", `Unsupported parameter: ${key}`);
  }
}
