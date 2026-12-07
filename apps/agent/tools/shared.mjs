import Type from "../runtime/typebox.mjs";
import { createPublicToolContracts } from "./contracts.mjs";
export const TOOL_CONTRACTS = createPublicToolContracts(Type);
const PRETTY_TOOL_JSON_LIMIT = 1024;
export function formatToolJson(result) {
  const compact = JSON.stringify(result);
  if (!compact || compact.length > PRETTY_TOOL_JSON_LIMIT) return compact;
  return JSON.stringify(result, null, 2);
}
export function toolResult(result, text = formatToolJson(result)) {
  return { content: [{ type: "text", text }], details: { result } };
}
