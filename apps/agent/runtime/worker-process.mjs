import { integerPolicy } from "../platform/runtime-policy.mjs";
import { fork } from "node:child_process";
import { appendFileSync, lstatSync, renameSync } from "node:fs";
import { join } from "node:path";
import { piModulePath } from "./source.mjs";
import { createViewReplica } from "../transport/view-stream.mjs";

const MAX_DIAGNOSTIC_LOG_BYTES = 262_144;

export function appendWorkerDiagnostic(diagnosticFile, chunk) {
  if (!diagnosticFile) return;
  try {
    const info = lstatSync(diagnosticFile, { throwIfNoEntry: false });
    if (info) {
      if (!info.isFile() || info.isSymbolicLink()) return;
      if (info.size >= MAX_DIAGNOSTIC_LOG_BYTES) {
        try {
          renameSync(diagnosticFile, `${diagnosticFile}.1`);
        } catch {
          return;
        }
      }
    }
    appendFileSync(diagnosticFile, chunk, { mode: 0o600 });
  } catch { /* Never let diagnostic logging disrupt worker supervision. */ }
}

/** One supervised process and one in-flight startup per durable session. */
export function startSessionWorker({ sourceRoot, packageRoot, metadata, producerToken, model, onView, onExit, onHostRequest }) {
  const requestTimeout = integerPolicy(process.env, "CORAGENT_WORKER_REQUEST_TIMEOUT_MS", 60_000);
  const startupTimeout = integerPolicy(process.env, "CORAGENT_WORKER_STARTUP_TIMEOUT_MS", 60_000);
  const pending = new Map();
  const viewReplica = createViewReplica();
  let nextId = 0, ready = false, stopped = false, exited = false, closePromise;
  const diagnosticFile = process.env.CORAGENT_PI_DIAGNOSTIC_FILE;
  const child = fork(join(packageRoot, "apps/agent/runtime/worker.mjs"), [], {
    cwd: metadata.cwd,
    execArgv: ["--import", piModulePath("resolver", sourceRoot)],
    env: { ...process.env, CORAGENT_PI_RUNTIME_ROOT: sourceRoot, CORAGENT_PACKAGE_ROOT: packageRoot,
      CORAGENT_INPUT_PRODUCER_TOKEN: producerToken },
    stdio: ["ignore", "ignore", diagnosticFile ? "pipe" : "inherit", "ipc"],
  });
  if (child.stderr) {
    child.stderr.on("data", chunk => {
      process.stderr.write(chunk);
      appendWorkerDiagnostic(diagnosticFile, chunk);
    });
  }
  // `close` also fires when spawning fails and there is no `exit` event.
  const ended = new Promise(resolve => child.once("close", resolve));
  function fail(cause) {
    for (const request of pending.values()) { clearTimeout(request.timer); request.reject(cause); }
    pending.clear();
  }
  function request(method, params, timeoutMs = requestTimeout) {
    if (exited || !child.connected) return Promise.reject(Object.assign(new Error("Session worker is unavailable"), { code: "worker_unavailable" }));
    return new Promise((resolve, reject) => {
      const id = ++nextId;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(Object.assign(new Error(`Stopped waiting for worker request: ${method}; execution may continue`), { code: "request_timeout", action_outcome: "unknown", retry_safe: false }));
      }, timeoutMs);
      timer.unref();
      pending.set(id, { resolve, reject, timer });
      child.send({ id, method, params }, error => {
        if (error && pending.delete(id)) { clearTimeout(timer); reject(error); }
      });
    });
  }
  child.on("message", message => {
    if (message.type === "view") {
      try { const view = viewReplica.apply(message.frame); if (view) onView(view); }
      catch (cause) { fail(cause); child.kill("SIGTERM"); }
      return;
    }
    if (message.type === "host_request" && onHostRequest) {
      void Promise.resolve().then(() => onHostRequest(message.method, message.params ?? {})).then(
        result => { if (!exited && child.connected) child.send({ type: "host_response", id: message.id, result }); },
        cause => {
          if (!exited && child.connected) {
            child.send({ type: "host_response", id: message.id, error: { code: cause?.code || "host_request_failed", message: cause?.message || String(cause) } });
          }
        },
      );
      return;
    }
    const waiting = pending.get(message.id);
    if (!waiting) return;
    clearTimeout(waiting.timer); pending.delete(message.id);
    if (message.error) waiting.reject(Object.assign(new Error(message.error.message), { code: message.error.code }));
    else waiting.resolve(message.result);
  });
  child.on("error", cause => { fail(cause); });
  child.once("exit", (code, signal) => {
    exited = true;
    fail(Object.assign(new Error(`Session worker exited: ${signal || code}`), { code: "worker_unavailable" }));
    if (ready && !stopped) onExit?.({ code, signal });
  });
  async function close() {
    if (closePromise) return closePromise;
    stopped = true;
    closePromise = (async () => {
      if (exited) return;
      try { await request("close", {}, 5000); } catch { /* Force termination below. */ }
      if (!exited) child.kill("SIGTERM");
      const timer = setTimeout(() => child.kill("SIGKILL"), 5000);
      try { await ended; } finally { clearTimeout(timer); }
    })();
    return closePromise;
  }
  const startup = request("open", { metadata, model }, startupTimeout).then(value => { ready = true; return value; });
  return { pid: child.pid, request, close, startup, isClosed: () => exited || stopped };
}
