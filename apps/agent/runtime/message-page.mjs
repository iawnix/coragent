import { createHash } from "node:crypto";

const invalid = message => Object.assign(new Error(message), { code: "invalid_query" });
export function validateMessagePage(args = {}) {
  if (!args || typeof args !== "object" || Array.isArray(args)
    || Object.keys(args).some(key => !["after_entry", "limit", "cursor"].includes(key))) throw invalid("Invalid message page arguments");
  const { after_entry = 0, limit = 50, cursor } = args;
  if (!Number.isSafeInteger(after_entry) || after_entry < 0 || !Number.isSafeInteger(limit) || limit < 1 || limit > 100) throw invalid("Message page requires nonnegative after_entry and limit 1–100");
  if (cursor !== undefined && (typeof cursor !== "string" || !cursor || cursor.length > 1024)) throw invalid("Invalid message cursor");
  return { after_entry, limit, cursor };
}

const digest = text => createHash("sha256").update(text).digest("hex");
const textOf = entry => (entry.model || []).filter(message => message.role === "assistant").map(message => {
  if (typeof message.content === "string") return message.content;
  return (message.content || []).filter(block => block.type === "text" && typeof block.text === "string").map(block => block.text).join("\n");
}).filter(Boolean).join("\n");

function parseResumeCursor(cursor, afterEntry, scope) {
  if (cursor === undefined) return undefined;
  let resume;
  try { resume = JSON.parse(Buffer.from(cursor, "base64url").toString("utf8")); } catch { throw invalid("Invalid message cursor"); }
  if (!resume || resume.scope !== scope || !Number.isSafeInteger(resume.entry) || resume.entry <= 0
    || !Number.isSafeInteger(resume.previous) || resume.previous < 0
    || !Number.isSafeInteger(resume.offset) || resume.offset < 0 || typeof resume.digest !== "string") {
    throw invalid("Message cursor belongs to another page or session");
  }
  return resume;
}

export function messagePageStartId(args = {}, scope = "") {
  const { after_entry, cursor } = validateMessagePage(args);
  const resume = parseResumeCursor(cursor, after_entry, scope);
  return resume ? resume.entry : after_entry + 1;
}

/** Bound output before Worker IPC and Host framing. Large messages are chunked
 * with a content-bound cursor; no silent truncation or full-view transfer. */
export function messagePage(entries, args = {}, scope = "", maxBytes = 512 * 1024) {
  const { after_entry, limit, cursor } = validateMessagePage(args);
  const resume = parseResumeCursor(cursor, after_entry, scope);
  const messages = [];
  let remaining = maxBytes - 1024, nextCursor = null, lastEntry = Math.max(after_entry, resume?.previous ?? 0);
  let foundResume = !resume;
  for (const entry of entries) {
    // A compaction head is deliberately emitted before retained entries even
    // when its numeric ID is newer. A cursor, once present, is the authoritative
    // resume position and must not be combined with the previous page's hint.
    if (!resume && entry.id <= after_entry) continue;
    if (resume && !foundResume && entry.id !== resume.entry) continue;
    const text = textOf(entry);
    if (!text) continue;
    const identity = digest(text);
    let offset = 0;
    if (resume && !foundResume) {
      if (entry.id !== resume.entry || identity !== resume.digest || resume.offset >= text.length) {
        throw Object.assign(new Error("Message changed or was compacted; restart the page"), { code: "message_page_changed" });
      }
      offset = resume.offset; foundResume = true;
    }
    const encodeCursor = position => Buffer.from(JSON.stringify({ scope, entry: entry.id, previous: lastEntry, offset: position, digest: identity })).toString("base64url");
    if (messages.length >= limit || remaining < 128) { nextCursor = encodeCursor(offset); break; }
    let low = offset, high = text.length;
    while (low < high) {
      const end = Math.ceil((low + high) / 2);
      if (Buffer.byteLength(JSON.stringify(text.slice(offset, end))) + 128 <= remaining) low = end;
      else high = end - 1;
    }
    // Do not split a UTF-16 surrogate pair across chunks.
    if (low < text.length && /[\uD800-\uDBFF]/u.test(text[low - 1] || "")) low--;
    if (low === offset) { nextCursor = encodeCursor(offset); break; }
    const chunk = text.slice(offset, low);
    messages.push({ entry_id: entry.id, text: chunk, offset, complete: low === text.length });
    remaining -= Buffer.byteLength(JSON.stringify(chunk)) + 128;
    if (low < text.length) { nextCursor = encodeCursor(low); break; }
    lastEntry = Math.max(lastEntry, entry.id);
  }
  if (!foundResume) throw Object.assign(new Error("Message cursor is no longer available; restart the page"), { code: "message_page_changed" });
  return { messages, next_cursor: nextCursor, next_after_entry: nextCursor ? lastEntry : null, last_entry: lastEntry };
}
