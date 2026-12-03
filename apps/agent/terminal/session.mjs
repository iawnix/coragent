import { randomUUID } from "node:crypto";
import { MONITOR_MUTATIONS } from "../contracts/monitor.mjs";

/** Host-selected session changes. Never trust a user-provided cwd or descriptor. */
export function createTerminalSession({ request, workspaceId, sessionId, switchSession, quit, signal }) {
  const checkAborted = callSignal => {
    signal?.throwIfAborted();
    callSignal?.throwIfAborted();
  };
  return {
    sessionId,
    workspaceId,
    signal,
    quit,
    subscribeMonitor(onChange, onError) {
      return request.subscribeMonitor?.(workspaceId, sessionId, onChange, onError) || (() => {});
    },
    async monitor(method = "monitor/overview", params = {}, { signal: callSignal } = {}) {
      checkAborted(callSignal);
      const scope = { workspace_id: workspaceId, session_id: sessionId };
      const control = MONITOR_MUTATIONS.includes(method);
      if (control && params.user_task_id) {
        let task, cursor;
        do {
          const page = await request("monitor/tasks", { ...scope, limit: 100, ...(cursor ? { cursor } : {}) });
          checkAborted(callSignal);
          task = page.items.find(item => item.user_task_id === params.user_task_id);
          cursor = page.next_cursor;
        } while (!task && cursor);
        if (!task) throw Object.assign(new Error("User task does not exist in this session"), { code: "task_not_found" });
        params = { ...params, expected_revision: task.revision };
      }
      checkAborted(callSignal);
      const result = await request(method, { ...scope, ...params,
        ...(control ? { request_id: `terminal-monitor-${randomUUID()}` } : {}) });
      checkAborted(callSignal);
      return result;
    },
    async list({ signal: callSignal } = {}) {
      checkAborted(callSignal);
      const result = await request("session/list", { workspace_id: workspaceId });
      checkAborted(callSignal);
      return result.sessions.filter(session => session.workspace_id === workspaceId);
    },
    async resume(targetId, { signal: callSignal } = {}) {
      checkAborted(callSignal);
      if (targetId === sessionId) return;
      const sessions = await this.list({ signal: callSignal });
      if (!sessions.some((session) => session.session_id === targetId)) {
        throw new Error("Session is not available in this workspace. Use /resume to choose a session.");
      }
      checkAborted(callSignal);
      const result = await request("session/resume", {
        request_id: `terminal-resume-${randomUUID()}`,
        workspace_id: workspaceId,
        session_id: targetId,
        presentation: "terminal",
      });
      checkAborted(callSignal);
      if (result.session?.workspace_id !== workspaceId || result.session?.session_id !== targetId
        || result.client?.session_id !== targetId) throw new Error("Host returned an unexpected session");
      switchSession(targetId);
    },
  };
}

/** Each run owns its TUI/connection; await disposal before opening the next. */
export async function runTerminalSessions({ command, run, createFacet, request, workspaceId }) {
  if (!command.sessionId || !workspaceId) throw new Error("Terminal requires a Host-selected workspace and session");
  let selected = command.sessionId;
  while (selected) {
    let next;
    const lifetime = new AbortController();
    const onSignal = () => { next = undefined; lifetime.abort(); };
    for (const signal of ["SIGTERM", "SIGHUP"]) process.on(signal, onSignal);
    const session = createTerminalSession({
      request, workspaceId, sessionId: selected, signal: lifetime.signal,
      switchSession(id) { next = id; lifetime.abort(); },
      quit() { lifetime.abort(); },
    });
    try {
      const facetLoader = await createFacet(session);
      await run({ ...command, sessionId: selected }, { signal: lifetime.signal, requireExistingSession: true, facetLoader });
    } finally {
      for (const signal of ["SIGTERM", "SIGHUP"]) process.off(signal, onSignal);
      lifetime.abort();
    }
    selected = next;
  }
}
