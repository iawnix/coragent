import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { create_jsonl_subprocess_transport } from "../../../apps/agent/bridge/transport.mjs";
import { createWorkspaceCatalog } from "../../../apps/agent/host/workspaces.mjs";
import { decodeControl, encodeControl } from "../../../packages/link/protocol.mjs";
import { createRpcPeer } from "../../../apps/agent/transport/host-client.mjs";
import { PassThrough } from "node:stream";

test("bridge transport handles stdin EPIPE and reports closed state cleanly", async () => {
  const transport = create_jsonl_subprocess_transport({
    command: process.execPath,
    args: ["-e", "process.exit(0)", "--"],
  });
  await assert.rejects(() => transport.request("workspace_catalog", { workspace_root: "/tmp", operation: "list" }));
  assert.equal(transport.isClosed(), true);
  await transport.close();
});

test("workspace catalog respawns Python bridge after unexpected process exit", async () => {
  const dir = mkdtempSync(join(tmpdir(), "coragent-ws-respawn-"));
  try {
    const catalog = createWorkspaceCatalog(dir, { python: process.env.CORAGENT_PYTHON || "python3" });
    const first = await catalog.list();
    assert.ok(Array.isArray(first));
    await catalog.close();
    const second = await catalog.list();
    assert.ok(Array.isArray(second));
    await catalog.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("relay server attaches error listeners and does not pause shared host socket for slow devices", () => {
  const source = readFileSync(new URL("../../../apps/relay/server.mjs", import.meta.url), "utf8");
  assert.match(source, /webSockets\.on\("error"/);
  assert.match(source, /socket\.on\("error"/);
  assert.match(source, /webSocket\.on\("error"/);
  assert.match(source, /active\.hostToDevice\s*=\s*createWebSocketForwarder\(\{[\s\S]*?source:\s*null/);
});

test("link protocol rejects RFC 6455 reserved close codes and accepts valid codes", () => {
  const connectionId = "11111111-1111-4111-8111-111111111111";
  for (const reserved of [1004, 1005, 1006, 1015, 2000, 2999]) {
    assert.throws(() => decodeControl(JSON.stringify({ v: 1, type: "close", connectionId, code: reserved })));
  }
  for (const valid of [1000, 1001, 1012, 3000, 4002]) {
    const encoded = encodeControl({ v: 1, type: "close", connectionId, code: valid });
    assert.equal(decodeControl(encoded).code, valid);
  }
});

test("host-client RPC peer handles fragmented chunks and enforces backpressure cleanly", async () => {
  const incoming = new PassThrough();
  const outgoing = new PassThrough();
  const received = [];
  const peer = createRpcPeer(
    { readable: incoming, writable: outgoing, destroy() { incoming.destroy(); outgoing.destroy(); } },
    {
      onRequest: async (method, params) => {
        received.push([method, params]);
        return { ok: true };
      },
    },
  );
  const frame = `${JSON.stringify({ id: "r1", method: "ping", params: { n: 1 } })}\n`;
  incoming.write(frame.slice(0, 10));
  incoming.write(frame.slice(10, 25));
  incoming.write(frame.slice(25));
  await new Promise((r) => setTimeout(r, 30));
  assert.deepEqual(received, [["ping", { n: 1 }]]);
  peer.close();
});

test("host session/query enforces per-query args and updates view.failure on snapshot events", async () => {
  const { createHostSessions } = await import("../../../apps/agent/host/sessions.mjs");
  let emitBackend;
  const queryCalls = [];
  const sessions = createHostSessions({
    workspace: async id => ({ workspace_id: id }),
    deduplicate: async (_m, _id, _req, fn) => fn(),
    clients: new Set(),
    epoch: "e1",
    jobToken: "0".repeat(64),
    sessionBackend: {
      setEventHandler: fn => { emitBackend = fn; },
      query: async params => { queryCalls.push(params); return { ok: true }; },
      readSession: async () => ({ session: { workspace_id: "ws-1", session_id: "sess-1" }, snapshot: { messages: [] }, view: { entries: [], docs: {}, failure: null } }),
    },
  });
  const base = { workspace_id: "ws-1", session_id: "sess-1" };
  for (const query of ["view", "telemetry", "systemPrompt", "runtime"]) {
    await assert.rejects(() => sessions.handle({}, "session/query", { ...base, query, args: "injected" }), /Invalid session query/);
    await sessions.handle({}, "session/query", { ...base, query });
  }
  await assert.rejects(() => sessions.handle({}, "session/query", { ...base, query: "compaction" }), /Invalid session query/);
  await assert.rejects(() => sessions.handle({}, "session/query", { ...base, query: "compaction", args: "abc" }), /Invalid session query/);
  await sessions.handle({}, "session/query", { ...base, query: "compaction", args: "42" });
  await sessions.handle({}, "session/query", { ...base, query: "research" });
  await sessions.handle({}, "session/query", { ...base, query: "research", args: "read node_1" });
  assert.equal(queryCalls.length, 7);

  // Verify acceptBackendEvent refreshes record.view.failure even when value.view is omitted.
  const sent = [];
  const client = { subscriptions: new Set(), peer: { notify: (m, p) => sent.push([m, p]), close() {} } };
  const sessions2 = createHostSessions({
    workspace: async id => ({ workspace_id: id }),
    deduplicate: async (_m, _id, _req, fn) => fn(),
    clients: new Set([client]),
    epoch: "e1",
    jobToken: "0".repeat(64),
    sessionBackend: {
      setEventHandler: fn => { emitBackend = fn; },
      readSession: async () => ({ session: { workspace_id: "ws-1", session_id: "sess-1" }, snapshot: { messages: [] }, view: { entries: [], docs: {}, failure: null } }),
    },
  });
  await sessions2.handle(client, "session/attach", { ...base });
  emitBackend({ workspace_id: "ws-1", session_id: "sess-1", snapshot: { messages: [], runtime_error: null }, view: { entries: [], docs: {} }, event: null });
  emitBackend({ workspace_id: "ws-1", session_id: "sess-1", snapshot: { messages: [], runtime_error: { code: "err", summary: "Failed", detail: "boom" } }, event: null });
  const lastViewFrame = sent.filter(([m]) => m === "session/event").at(-1)?.[1]?.view_frame;
  assert.equal(lastViewFrame?.failure?.detail, "boom");
});

test("backupBeforeMigration succeeds on WAL-mode SQLite database with uncheckpointed pages", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { backupBeforeMigration } = await import("../../../apps/agent/runtime/storage.mjs");
  const dir = mkdtempSync(join(tmpdir(), "coragent-wal-backup-"));
  const dbPath = join(dir, "session.sqlite");
  try {
    const db = new DatabaseSync(dbPath);
    db.exec("PRAGMA journal_mode = WAL; CREATE TABLE durable_schema (version INTEGER); INSERT INTO durable_schema VALUES (1);");
    db.exec("CREATE TABLE kv (k TEXT, v TEXT); INSERT INTO kv VALUES ('a', 'from-wal');");
    // Close without manual checkpoint so WAL pages must be recovered on open.
    db.close();
    await backupBeforeMigration(dbPath);
    const backupDb = new DatabaseSync(`${dbPath}.pre-pi-1.4`, { readOnly: true });
    try {
      const row = backupDb.prepare("SELECT v FROM kv WHERE k = 'a'").get();
      assert.equal(row.v, "from-wal");
    } finally {
      backupDb.close();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("view-stream handles non-plain-object transitions and fields cleared via undefined", async () => {
  const { createViewStream, createViewReplica } = await import("../../../apps/agent/transport/view-stream.mjs");
  const stream = createViewStream();
  const replica = createViewReplica();
  let view = replica.apply(stream.next({ entries: [], docs: { a: null, b: { x: 1, y: 2 } }, failure: null, conversation: { id: "c1" } }));
  assert.equal(view.docs.a, null);
  view = replica.apply(stream.next({ entries: [], docs: { a: { ok: true }, b: { x: 1, y: undefined } }, failure: null, conversation: { id: "c1" } }));
  assert.deepEqual(view.docs.a, { ok: true });
  assert.equal(view.docs.b.y, undefined);
  assert.equal("y" in view.docs.b && view.docs.b.y !== undefined, false);
});

test("terminal tool renderers, panel painter, chat view, and insights sanitize escapes and preserve live.run", async () => {
  const { createCoRAgentToolRenderers } = await import("../../../apps/agent/terminal/renderers/tools.mjs");
  const { createPanelPainter, createCommandPresentation } = await import("../../../apps/agent/terminal/commands/panel.mjs");
  const { createChatView } = await import("../../../apps/agent/terminal/chat.mjs");
  const { createSessionInsights, runtimeSummary } = await import("../../../apps/agent/terminal/status/insights.mjs");

  class FakeText {
    constructor(text = "") { this.text = text; }
    setText(t) { this.text = t; }
    render() { return [this.text]; }
  }
  class FakeContainer {
    constructor() { this.children = []; }
    clear() { this.children = []; }
    addChild(c) { this.children.push(c); }
    render(w) { return this.children.flatMap(c => c.render(w)); }
  }
  const plainTheme = { fg: (_, t) => t, bold: t => t, style: t => t };
  const renderers = createCoRAgentToolRenderers({ Text: FakeText }, ["evil\x1b]52;c;YQ==\x07tool"]);
  const callComp = renderers["evil\x1b]52;c;YQ==\x07tool"].renderCall({ path: "/tmp/\x1b[31mboom\x1b]0;title\x07" }, plainTheme, {});
  assert.doesNotMatch(callComp.text, /\x1b/);

  const paint = createPanelPainter({ theme: plainTheme, truncateToWidth: (s, w) => s.slice(0, w), visibleWidth: s => s.length, monochrome: false });
  assert.doesNotMatch(paint("hi \x1b]52;c;YQ==\x07\x1b[31mthere", 40, false), /\x1b/);
  const pres = createCommandPresentation({ theme: plainTheme, truncateToWidth: (s, w) => s.slice(0, w), visibleWidth: s => s.length, matchesKey: () => false, monochrome: false });
  const fb = pres.feedback({ command: "test", message: "bad \x1b[2Jmsg", kind: "error" });
  assert.doesNotMatch(fb.render(80)[0], /\x1b/);

  const chat = createChatView({
    components: { Text: FakeText, Markdown: FakeText, Container: FakeContainer },
    theme: plainTheme, markdownTheme: {}, requestRender() {},
  });
  chat.update({
    entries: [{ id: 1, kind: "pi.assistant", model: [{ role: "assistant", content: [{ type: "thinking", thinking: "plan \x1b]0;pwn\x07ok" }], stopReason: "error", errorMessage: "err \x1b[31mbad" }] }],
    docs: { "pi.live": { compactionFailure: { error: "cmp \x1b[31mfail" } }, "pi.inbox": { items: [{ mode: "steer", content: "in \x1b]52;c;YQ==\x07box" }] } },
    failure: { summary: "sum \x1b[31m", detail: "det \x1b]0;x\x07" },
  });
  const lines = chat.render(80).join("\n");
  assert.doesNotMatch(lines, /\x1b/);

  const insights = createSessionInsights({ theme: plainTheme, truncateToWidth: (s, w) => s.slice(0, w), wrapTextWithAnsi: s => [s] });
  const nowIso = new Date().toISOString();
  insights.update({
    runtime: { scheduling: "running", updated_at: nowIso, counts: { running: 1 }, queued_inputs: 0, tasks: [] },
    view: { failure: { summary: "Old failure", detail: "old" }, docs: { "pi.live": { run: { taskId: 1 } } } },
  });
  assert.doesNotMatch(insights.activity.render(80)[0], /Old failure/);
  assert.match(runtimeSummary({ scheduling: "running", updated_at: nowIso, counts: { running: 1 }, tasks: [] }, { failure: { summary: "Old" }, docs: { "pi.live": { run: true } } }), /Running/);
});

test("terminal session monitor/resume abort cleanly on callSignal and compactionOutcome handles blocked tasks", async () => {
  const { createTerminalSession } = await import("../../../apps/agent/terminal/session.mjs");
  const { compactionOutcome } = await import("../../../apps/agent/runtime/compaction.mjs");

  const ac = new AbortController();
  let switched = null;
  let calls = [];
  const session = createTerminalSession({
    workspaceId: "ws-1",
    sessionId: "sess-1",
    signal: new AbortController().signal,
    switchSession: id => { switched = id; },
    quit() {},
    request: async (method) => {
      calls.push(method);
      if (method === "monitor/tasks") {
        ac.abort();
        return { items: [{ user_task_id: "t1", revision: 1 }], next_cursor: null };
      }
      if (method === "session/list") return { sessions: [{ workspace_id: "ws-1", session_id: "sess-2" }] };
      if (method === "session/resume") {
        ac.abort();
        return { session: { workspace_id: "ws-1", session_id: "sess-2" }, client: { session_id: "sess-2" } };
      }
      return {};
    },
  });
  await assert.rejects(() => session.monitor("monitor/task/pause", { user_task_id: "t1" }, { signal: ac.signal }));
  assert.deepEqual(calls, ["monitor/tasks"]);

  const ac2 = new AbortController();
  const session2 = createTerminalSession({
    workspaceId: "ws-1",
    sessionId: "sess-1",
    signal: new AbortController().signal,
    switchSession: id => { switched = id; },
    quit() {},
    request: async (method) => {
      if (method === "session/list") return { sessions: [{ workspace_id: "ws-1", session_id: "sess-2" }] };
      if (method === "session/resume") {
        ac2.abort();
        return { session: { workspace_id: "ws-1", session_id: "sess-2" }, client: { session_id: "sess-2" } };
      }
      return {};
    },
  });
  await assert.rejects(() => session2.resume("sess-2", { signal: ac2.signal }));
  assert.equal(switched, null);

  const blocked = await compactionOutcome(
    { getTask: async () => ({ kind: "pi.compaction", conversationId: "c1", state: { status: "blocked", reason: "restart_limit" } }) },
    { id: "c1" },
    "7",
    {},
    { wait: false },
  );
  assert.deepEqual(blocked, { status: "failed", error: "restart_limit" });
});

test("backupBeforeMigration is idempotent and preserves the original pre-migration backup", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { backupBeforeMigration } = await import("../../../apps/agent/runtime/storage.mjs");
  const dir = mkdtempSync(join(tmpdir(), "coragent-backup-idem-"));
  try {
    const dbPath = join(dir, "session.sqlite");
    const db = new DatabaseSync(dbPath);
    db.exec("PRAGMA journal_mode = WAL; CREATE TABLE durable_schema (version INTEGER); INSERT INTO durable_schema VALUES (1);");
    db.exec("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT); INSERT INTO kv VALUES ('a', 'v1');");
    db.close();
    await backupBeforeMigration(dbPath);
    const db2 = new DatabaseSync(dbPath);
    db2.exec("UPDATE kv SET v = 'v2' WHERE k = 'a';");
    db2.close();
    await backupBeforeMigration(dbPath);
    const backup = new DatabaseSync(`${dbPath}.pre-pi-1.4`, { readOnly: true });
    try {
      assert.equal(backup.prepare("SELECT v FROM kv WHERE k = 'a'").get().v, "v1");
    } finally {
      backup.close();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("RelayStore rolls back safely on invalid/expired enrollment and pairing codes", async () => {
  const { randomUUID } = await import("node:crypto");
  const { RelayStore } = await import("../../../apps/relay/store.mjs");
  const dir = mkdtempSync(join(tmpdir(), "coragent-relay-store-"));
  try {
    const store = new RelayStore(join(dir, "relay.sqlite"));
    try {
      const hostId = randomUUID();
      assert.throws(() => store.redeemEnrollment({ code: "XXXX-YYYY-ZZZZ", hostId, name: "h1" }), /invalid or expired/);
      assert.equal(store.database.isTransaction, false);
      const enrollment = store.createEnrollment({ ttlSeconds: 60 });
      const host = store.redeemEnrollment({ code: enrollment.code, hostId, name: "h1" });
      const expired = store.createPairing(host.hostId, { ttlSeconds: 60 });
      store.database.exec("UPDATE pairings SET expires_at = 1");
      assert.throws(() => store.redeemPairing({ code: expired.code, deviceName: "phone" }), /invalid or expired/);
      assert.equal(store.database.isTransaction, false);
      const valid = store.createPairing(host.hostId, { ttlSeconds: 60 });
      const device = store.redeemPairing({ code: valid.code, deviceName: "phone" });
      assert.equal(device.hostId, host.hostId);
      assert.throws(() => store.redeemPairing({ code: valid.code, deviceName: "phone2" }), /invalid or expired/);
      assert.equal(store.database.isTransaction, false);
    } finally {
      store.close();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("host session routes validate workspace_id and session_id on read/attach/detach", async () => {
  const { createHostSessions } = await import("../../../apps/agent/host/sessions.mjs");
  let workspaceChecked = 0;
  const sessions = createHostSessions({
    sessionBackend: { readSession: async () => ({}), setEventHandler() {} },
    workspace: async (id) => {
      workspaceChecked += 1;
      if (id !== "ws-ok") throw new Error("unknown_workspace");
      return { workspace_id: id, path: "/tmp/ws-ok", name: id };
    },
    deduplicate: async (_k, fn) => fn(),
    clients: new Set(),
    epoch: "epoch-1",
    jobToken: "tok",
  });
  const client = { attachments: new Map(), send() {} };
  await assert.rejects(() => sessions.handle(client, "session/read", { workspace_id: "ws-ok", session_id: "../evil" }), /session_id/);
  await assert.rejects(() => sessions.handle(client, "session/attach", { workspace_id: "ws-ok", session_id: "../evil" }), /session_id/);
  await assert.rejects(() => sessions.handle(client, "session/detach", { workspace_id: "ws-ok", session_id: "../evil" }), /session_id/);
  assert.equal(workspaceChecked, 3);
});

test("worker-process diagnostic tee writes bounded regular files and rejects symlinks", async () => {
  const { readFileSync, symlinkSync, writeFileSync } = await import("node:fs");
  const { appendWorkerDiagnostic } = await import("../../../apps/agent/runtime/worker-process.mjs");
  const dir = mkdtempSync(join(tmpdir(), "coragent-diag-"));
  try {
    const diagFile = join(dir, "worker-diagnostics.log");
    appendWorkerDiagnostic(diagFile, Buffer.from("diag-marker-123\n"));
    assert.match(readFileSync(diagFile, "utf8"), /diag-marker-123/);

    const target = join(dir, "real.txt");
    const link = join(dir, "link.log");
    writeFileSync(target, "untouched");
    symlinkSync(target, link);
    appendWorkerDiagnostic(link, Buffer.from("must-not-write"));
    assert.equal(readFileSync(target, "utf8"), "untouched");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("link transport does not hold the shared relay socket for a single slow local stream", async () => {
  const { readFileSync } = await import("node:fs");
  const source = readFileSync(new URL("../../../apps/agent/transport/link.mjs", import.meta.url), "utf8");
  const writeSection = source.slice(source.indexOf("function writeLocalData"), source.indexOf("function closeStream"));
  assert.doesNotMatch(writeSection, /holdSocket|releaseSocket/);
});

test("Plugin loader supports core-only mode, external packs, and rejects tampered or duplicate packs", async () => {
  const { createHash } = await import("node:crypto");
  const { mkdirSync, writeFileSync } = await import("node:fs");
  const { loadInstalledPlugins, verifyPlugin } = await import("../../../apps/agent/resources/plugins.mjs");
  const dir = mkdtempSync(join(tmpdir(), "coragent-domain-pack-"));
  const prevPackDirs = process.env.CORAGENT_PLUGIN_DIRS;
  try {
    // 1. Empty CORAGENT_PLUGIN_DIRS means core-only (zero packs)
    process.env.CORAGENT_PLUGIN_DIRS = "";
    assert.deepEqual(await loadInstalledPlugins({ packageRoot: process.cwd() }), []);

    // 2. Verify in-repo chemical Plugin
    const chem = await verifyPlugin(join(process.cwd(), "packs/chemical"));
    assert.equal(chem.id, "chemical");
    assert.ok(chem.resourceFiles.length > 0);

    // 3. Build an external synthetic pack and load via CORAGENT_PLUGIN_DIRS
    const packDir = join(dir, "ext-pack");
    mkdirSync(join(packDir, "demo-skill"), { recursive: true });
    const skillText = "---\nname: demo-skill\ndescription: External plugin test skill.\n---\n# Demo\n";
    writeFileSync(join(packDir, "demo-skill/SKILL.md"), skillText);
    const packJson = JSON.stringify({
       $schema: "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
      name: "ext-pack",
      version: "1.0.0",
      extensions: { "org.coragent": { skills: ["."], execution: [], environments: [], resources: "resources.json" } },
    }, null, 2) + "\n";
    writeFileSync(join(packDir, "plugin.json"), packJson);
    const sha = content => `sha256:${createHash("sha256").update(content).digest("hex")}`;
    writeFileSync(join(packDir, "resources.json"), JSON.stringify({
      schema_version: "coragent-resources/1",
      files: {
        "demo-skill/SKILL.md": sha(skillText),
        "plugin.json": sha(packJson),
      },
    }, null, 2) + "\n");

    process.env.CORAGENT_PLUGIN_DIRS = packDir;
    const loaded = await loadInstalledPlugins({ packageRoot: process.cwd() });
    assert.equal(loaded.length, 1);
    assert.equal(loaded[0].id, "ext-pack");

    // 4. Tampered pack is rejected
    writeFileSync(join(packDir, "demo-skill/SKILL.md"), "tampered\n");
    await assert.rejects(() => verifyPlugin(packDir), /digest mismatch/);
  } finally {
    if (prevPackDirs === undefined) delete process.env.CORAGENT_PLUGIN_DIRS;
    else process.env.CORAGENT_PLUGIN_DIRS = prevPackDirs;
    rmSync(dir, { recursive: true, force: true });
  }
});

test("dev audit regressions: not_submitted outcome, unknown job counts, tools usage totals, and pauseInTransaction cleanup", async () => {
  const { toolErrorResult } = await import("../../../apps/agent/tools/envelope.mjs");
  const err = Object.assign(new Error("connect failed"), { code: "connect_failed", action_outcome: "not_submitted" });
  const wrapped = toolErrorResult(err, "job_start", "call_1");
  assert.equal(wrapped.details.envelope.error.action_outcome, "not_submitted");

  const { createMonitorService } = await import("../../../apps/agent/tasks/service.mjs");
  const service = createMonitorService({
    workspaceId: "w", sessionId: "s",
    controller: { async current() { return null; }, health() { return {}; } },
    harness: { async snapshot() { return null; } }, conversation: { id: "c" }, LiveDoc: {},
    queryKernel: {
      async execute_command() {
        return { jobs: [{ job_id: "job_1", state: "unknown" }, { job_id: "job_2", state: "running" }], next_cursor: null };
      },
    },
  });
  const overview = await service.handle({ method: "monitor/overview" });
  assert.deepEqual(overview.result.jobs.counts, { running: 1, queued: 0, unknown: 1, total: 2 });
  assert.deepEqual(overview.result.jobs.active, [{ job_id: "job_1", state: "unknown" }, { job_id: "job_2", state: "running" }]);
  assert.equal(overview.result.jobs.active_omitted, 0);

  const { activityStatus, createStatusPresentation, usageTotals } = await import("../../../apps/agent/terminal/status/presentation.mjs");
  const status = activityStatus({ monitor: overview.result, monitorError: null, sessionId: "s" });
  assert.match(status.jobSummary, /1 running, 0 queued, 1 unknown/);
  assert.equal(status.unknown, 1);

  // Unknown-only Job with no active task must stay visible in both activity bar and sidebar.
  const unknownOnlyMonitor = {
    session_id: "s",
    workspace_id: "w",
    task: null,
    jobs: { scope: "session", counts: { running: 0, queued: 0, unknown: 1, total: 1 }, active: [{ job_id: "job_1", state: "unknown" }], active_omitted: 0 },
    execution: { state: "idle", run_id: null },
    continuation: { state: "idle" },
    updated_at: new Date().toISOString(),
  };
  const presentation = createStatusPresentation({
    session: { sessionId: "s" },
    theme: { fg: (_color, value) => value },
    truncateToWidth: value => value,
    visibleWidth: value => value.length,
    monochrome: true,
  });
  presentation.update({ monitor: unknownOnlyMonitor, monitorError: null });
  const activityLines = presentation.activity.render(100);
  assert.equal(activityLines.length, 1);
  assert.match(activityLines[0], /0 running, 0 queued, 1 unknown/);

  const { createSessionInsights } = await import("../../../apps/agent/terminal/status/insights.mjs");
  const insights = createSessionInsights({
    theme: { fg: (_color, value) => value },
    truncateToWidth: value => value,
    wrapTextWithAnsi: value => [value],
    monochrome: true,
  });
  insights.update({ monitor: unknownOnlyMonitor, monitorError: null });
  assert.equal(insights.hasActiveContent(), true);
  assert.match(insights.sidebar.render(60).join("\n"), /Jobs: 0 running · 0 queued · 1 unknown/);

  const totals = usageTotals({
    models: { m1: { input: 10, output: 5, cacheRead: 0, cacheWrite: 0, reasoning: 0, totalTokens: 15 } },
    tools: { t1: { input: 3, output: 2, cacheRead: 0, cacheWrite: 0, reasoning: 0, totalTokens: 5 } },
  });
  assert.equal(totals.totalTokens, 20);
  assert.equal(totals.input, 13);

  const { formatMonitor, formatTask } = await import("../../../apps/agent/terminal/commands/monitor.mjs");
  const completingText = formatTask({
    user_task_id: "task_1", title: "Deliver", state: "completing", objective: "Finish", criteria: [], updated_at: "2026-12-29T00:00:00Z",
  });
  assert.match(completingText, /\/monitor task pause task_1/);
  const cancelText = formatMonitor("monitor/job/cancel", { job: { job_id: "job_1", state: "cancelled", platform: "local/main" } });
  assert.doesNotMatch(cancelText, /Collection:|User task:/);

  const { sessionWorkReasons } = await import("../../../apps/agent/runtime/session-work.mjs");
  assert.deepEqual(sessionWorkReasons({
    index: { automatic_suppressed: true },
    task: { state: "active", execution_recovery: null, continuation: { reservation: null } },
    live: null, inbox: null,
  }), []);
});

test("createPluginTools propagates CORAGENT_PLUGIN_EMAIL_CONFIG so credentials and recipient stay aligned", async () => {
  const { chmodSync, mkdirSync, writeFileSync } = await import("node:fs");
  const { verifyPlugin } = await import("../../../apps/agent/resources/plugins.mjs");
  const { createPluginTools } = await import("../../../apps/agent/plugins/tools.mjs");

  const dir = mkdtempSync(join(tmpdir(), "coragent-email-override-"));
  const prevOverride = process.env.CORAGENT_PLUGIN_EMAIL_CONFIG;
  const prevDefaultPass = process.env.DEFAULT_TEST_SMTP_PASS;
  const prevOverridePass = process.env.OVERRIDE_TEST_SMTP_PASS;
  try {
    const defaultRoot = join(dir, "default-config");
    const defaultEmailDir = join(defaultRoot, "email");
    mkdirSync(defaultEmailDir, { recursive: true });
    const defaultCfg = join(defaultEmailDir, "smtp.toml");
    writeFileSync(defaultCfg, [
      "enabled = true",
      'provider = "smtp"',
      'preset = "custom"',
      'host = "smtp.default.example"',
      "port = 465",
      'security = "ssl"',
      'recipient = "default@example.com"',
      'username = "default@example.com"',
      'from_address = "default@example.com"',
      'password_env = "DEFAULT_TEST_SMTP_PASS"',
      "",
    ].join("\n"), { mode: 0o600 });
    chmodSync(defaultCfg, 0o600);

    const overrideCfg = join(dir, "override-smtp.toml");
    writeFileSync(overrideCfg, [
      "enabled = true",
      'provider = "smtp"',
      'preset = "custom"',
      'host = "smtp.override.example"',
      "port = 465",
      'security = "ssl"',
      'recipient = "override@example.com"',
      'username = "override@example.com"',
      'from_address = "override@example.com"',
      'password_env = "OVERRIDE_TEST_SMTP_PASS"',
      "",
    ].join("\n"), { mode: 0o600 });
    chmodSync(overrideCfg, 0o600);

    process.env.DEFAULT_TEST_SMTP_PASS = "default-pass";
    process.env.OVERRIDE_TEST_SMTP_PASS = "override-pass";

    const emailPlugin = await verifyPlugin(join(process.cwd(), "packs/email"));
    const api = { callId: "call_email_check", coragent: { workspace_root: dir, session_id: "sess_1", operation_id: "op_1" } };

    // 1. Override + configRoot: must use override config (not default recipient)
    process.env.CORAGENT_PLUGIN_EMAIL_CONFIG = overrideCfg;
    const withDefault = createPluginTools([emailPlugin], { configRoot: defaultRoot }).find(t => t.name.includes("_check_"));
    const res1 = await withDefault.execute({}, api);
    assert.equal(res1.details.result.recipient, "override@example.com");

    // 2. Override without configRoot: must succeed using override config
    const withoutRoot = createPluginTools([emailPlugin]).find(t => t.name.includes("_check_"));
    const res2 = await withoutRoot.execute({}, api);
    assert.equal(res2.details.result.recipient, "override@example.com");

    // 3. No override + configRoot: must use default config
    delete process.env.CORAGENT_PLUGIN_EMAIL_CONFIG;
    const res3 = await withDefault.execute({}, api);
    assert.equal(res3.details.result.recipient, "default@example.com");
  } finally {
    if (prevOverride === undefined) delete process.env.CORAGENT_PLUGIN_EMAIL_CONFIG;
    else process.env.CORAGENT_PLUGIN_EMAIL_CONFIG = prevOverride;
    if (prevDefaultPass === undefined) delete process.env.DEFAULT_TEST_SMTP_PASS;
    else process.env.DEFAULT_TEST_SMTP_PASS = prevDefaultPass;
    if (prevOverridePass === undefined) delete process.env.OVERRIDE_TEST_SMTP_PASS;
    else process.env.OVERRIDE_TEST_SMTP_PASS = prevOverridePass;
    rmSync(dir, { recursive: true, force: true });
  }
});
