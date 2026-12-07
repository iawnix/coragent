import { createHash, randomUUID } from "node:crypto";
import { readFile, unlink, open, rename, mkdir, lstat, chmod } from "node:fs/promises";
import { join, dirname } from "node:path";
import { protocolError } from "../transport/host-client.mjs";
import { validateId } from "./validation.mjs";

export function createRequestStore(stateRoot) {
  const inFlight = new Map();
  // These records are execution identities, not a response cache. Deleting
  // even completed records makes an old retry look like a new mutation.
  // Retain them for the installation lifetime, including uncertain requests.
  async function deduplicate(scope, id, payload, perform) {
    validateId(id, "request_id");
    const digest = hash(stableJson(payload));
    const recordKey = hash(`${scope}:${id}:${payload.workspace_id ?? ""}:${payload.session_id ?? ""}`);
    const existing = inFlight.get(recordKey);
    if (existing) {
      if (existing.digest !== digest) throw protocolError("request_id_reused", "An idempotency key was reused with different parameters");
      return { ...await existing.promise, duplicate: true };
    }
    const path = join(stateRoot, "requests", `${recordKey}.json`);
    const promise = (async () => {
      let previous;
      try { previous = JSON.parse(await readFile(path, "utf8")); } catch (error) { if (error.code !== "ENOENT") throw error; }
      if (previous && previous.digest !== digest) throw protocolError("request_id_reused", "An idempotency key was reused with different parameters");
      if (previous?.state === "completed") return { ...previous.result, duplicate: true };
      // Input never enters this store. Other Host mutations retain uncertainty
      // after a crash instead of silently repeating a side effect.
      if (previous?.state === "pending") throw protocolError("request_uncertain", "The outcome of this request is uncertain; inspect current state before retrying");
      await writeAtomic(path, { digest, state: "pending", created_at: previous?.created_at || new Date().toISOString() });
      let result;
      try {
        result = await perform();
      } catch (error) {
        // Preserve unknown transport outcomes for explicit reconciliation.
        if (error.action_outcome === "not_executed" || error.action_outcome === "not_submitted") await unlink(path).catch(() => {});
        throw error;
      }
      const state = result?.retryable === true ? "retryable" : "completed";
      // If receipt persistence fails after the side effect, leave pending on
      // disk. A filesystem error must never erase the execution identity.
      await writeAtomic(path, { digest, state, result });
      return result;
    })();
    inFlight.set(recordKey, { digest, promise });
    try { return await promise; } finally { inFlight.delete(recordKey); }
  }

  return deduplicate;
}

function hash(value) { return createHash("sha256").update(value).digest("hex"); }
function stableJson(value) {
  if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`;
  if (value && typeof value === "object") return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${stableJson(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}
async function writeAtomic(path, value) {
  await mkdir(dirname(path), { recursive: true, mode: 0o700 });
  const parent = await lstat(dirname(path));
  if (!parent.isDirectory() || parent.isSymbolicLink()) throw protocolError("unsafe_path", "Host requests require a physical directory");
  await chmod(dirname(path), 0o700);
  const temporary = `${path}.${randomUUID()}.tmp`;
  try {
    const file = await open(temporary, "wx", 0o600);
    try { await file.writeFile(`${JSON.stringify(value)}\n`); await file.sync(); }
    finally { await file.close(); }
    await rename(temporary, path);
    const directory = await open(dirname(path), "r");
    try { await directory.sync(); } finally { await directory.close(); }
  } finally { await unlink(temporary).catch(() => {}); }
}
