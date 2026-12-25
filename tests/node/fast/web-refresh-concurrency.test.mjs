import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const APP_JS = readFileSync(new URL("../../../apps/web/static/app.js", import.meta.url), "utf8");

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function jsonResponse(payload, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return payload;
    },
  };
}

function makeSnapshot(workspaceId, title, jobId = "job_1") {
  return {
    snapshot: {
      workspace_id: workspaceId,
      nodes: [{ id: "node_1", title, status: "open", goal: `${title} goal` }],
      tasks: [],
      running_jobs: [{ job_id: jobId, state: "running", collection_state: "not_collected" }],
      uncollected_jobs: [],
      bounds: { omitted: { nodes: 0 } },
    },
  };
}

function makeRecords(titles, nextOffset = null) {
  return {
    records: titles.map((title, index) => ({
      ref: `rec_${index + 1}`,
      origin: "agent",
      kind: "note",
      created_at: "2026-12-25T00:00:00Z",
      title,
      content: `${title} body`,
    })),
    next_offset: nextOffset,
  };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

function mountApp(fetchImpl) {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) {
      const attrs = new Map();
      const el = {
        id,
        value: "",
        textContent: "",
        innerHTML: "",
        className: "",
        disabled: false,
        hidden: false,
        open: false,
        onclick: null,
        onchange: null,
        onsubmit: null,
        oncancel: null,
        onclose: null,
        setAttribute(name, value) {
          attrs.set(name, String(value));
        },
        removeAttribute(name) {
          attrs.delete(name);
        },
        getAttribute(name) {
          return attrs.get(name) ?? null;
        },
        replaceChildren() {
          this.innerHTML = "";
        },
        insertAdjacentHTML(_position, html) {
          this.innerHTML += html;
        },
        showModal() {
          this.open = true;
        },
        close() {
          this.open = false;
        },
        remove() {},
        before() {},
      };
      elements.set(id, el);
    }
    return elements.get(id);
  }

  for (const id of [
    "workspace", "refresh", "status", "progress", "jobs", "tasks",
    "search", "query", "origin", "records", "more",
    "detail", "detail-content", "detail-more", "close",
    "auth", "auth-form", "auth-error", "token",
  ]) {
    element(id);
  }

  const intervals = [];
  const listeners = new Map();
  const document = {
    hidden: false,
    getElementById(id) {
      return elements.get(id) ?? null;
    },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
    },
    createElement(tag) {
      return element(`created_${tag}_${elements.size}`);
    },
  };

  const context = {
    document,
    location: { origin: "http://127.0.0.1:8787", href: "http://127.0.0.1:8787/", pathname: "/" },
    URL,
    URLSearchParams,
    Date,
    fetch: (target, options) => fetchImpl(String(target), options),
    setInterval(fn, ms) {
      intervals.push({ fn, ms });
      return intervals.length;
    },
  };

  vm.runInNewContext(APP_JS, context, { filename: "apps/web/static/app.js" });
  return { elements, element, intervals, listeners, document };
}

test("submitting search while snapshot refresh is in flight preserves search results and restores status", async () => {
  const requests = [];
  let pendingSnapshot = null;
  let pendingSearch = null;
  let snapshotCount = 0;

  const { element } = mountApp(url => {
    requests.push(url);
    if (url.endsWith("/api/workspaces")) {
      return Promise.resolve(jsonResponse({
        workspaces: [{ workspace_id: "ws_1", label: "WS 1" }],
        default_workspace: "ws_1",
      }));
    }
    if (url.includes("/snapshot")) {
      snapshotCount++;
      if (snapshotCount === 1) {
        return Promise.resolve(jsonResponse(makeSnapshot("ws_1", "Initial node")));
      }
      pendingSnapshot = deferred();
      return pendingSnapshot.promise;
    }
    if (url.includes("/records")) {
      if (url.includes("query=barrier")) {
        pendingSearch = deferred();
        return pendingSearch.promise;
      }
      return Promise.resolve(jsonResponse(makeRecords(["Initial record"])));
    }
    throw new Error(`Unexpected request: ${url}`);
  });

  await flushMicrotasks();
  assert.match(element("status").textContent, /^已读取最新进度/);
  assert.match(element("records").innerHTML, /Initial record/);

  // Trigger a manual refresh and hold its /snapshot response in flight.
  element("refresh").onclick();
  await flushMicrotasks();
  assert.equal(element("status").textContent, "正在刷新…");
  assert.equal(element("refresh").disabled, true);
  assert.ok(pendingSnapshot);

  // Submit a search while refresh is still awaiting /snapshot.
  element("query").value = "barrier";
  element("search").onsubmit({ preventDefault() {} });
  await flushMicrotasks();
  assert.ok(pendingSearch);

  // Resolve the user's search first, then the in-flight snapshot refresh.
  pendingSearch.resolve(jsonResponse(makeRecords(["Barrier match"])));
  await flushMicrotasks();
  assert.match(element("records").innerHTML, /Barrier match/);

  const recordRequestsBeforeSnapshotFinish = requests.filter(u => u.includes("/records")).length;
  pendingSnapshot.resolve(jsonResponse(makeSnapshot("ws_1", "Updated node", "job_2")));
  await flushMicrotasks();

  // Snapshot rendered, user's search was not clobbered, button unlocked, and status restored.
  assert.match(element("progress").innerHTML, /Updated node/);
  assert.match(element("jobs").innerHTML, /job_2/);
  assert.match(element("records").innerHTML, /Barrier match/);
  assert.equal(requests.filter(u => u.includes("/records")).length, recordRequestsBeforeSnapshotFinish);
  assert.equal(element("refresh").disabled, false);
  assert.equal(element("refresh").getAttribute("aria-busy"), null);
  assert.notEqual(element("status").textContent, "正在刷新…");
  assert.match(element("status").textContent, /^已读取最新进度/);
});

test("submitting search while refresh's internal records fetch is in flight still restores status", async () => {
  let pendingRefreshRecords = null;
  let pendingUserSearch = null;
  let refreshRecordsCount = 0;

  const { element } = mountApp(url => {
    if (url.endsWith("/api/workspaces")) {
      return Promise.resolve(jsonResponse({
        workspaces: [{ workspace_id: "ws_1", label: "WS 1" }],
        default_workspace: "ws_1",
      }));
    }
    if (url.includes("/snapshot")) {
      return Promise.resolve(jsonResponse(makeSnapshot("ws_1", "Node A")));
    }
    if (url.includes("/records")) {
      if (url.includes("query=ts")) {
        pendingUserSearch = deferred();
        return pendingUserSearch.promise;
      }
      refreshRecordsCount++;
      if (refreshRecordsCount === 1) {
        return Promise.resolve(jsonResponse(makeRecords(["First load"])));
      }
      pendingRefreshRecords = deferred();
      return pendingRefreshRecords.promise;
    }
    throw new Error(`Unexpected request: ${url}`);
  });

  await flushMicrotasks();
  assert.match(element("status").textContent, /^已读取最新进度/);

  // Manual refresh finishes /snapshot and pauses on its internal /records fetch.
  element("refresh").onclick();
  await flushMicrotasks();
  assert.equal(element("status").textContent, "正在刷新…");
  assert.ok(pendingRefreshRecords);

  // User submits a newer search while refresh's internal /records fetch is in flight.
  element("query").value = "ts";
  element("search").onsubmit({ preventDefault() {} });
  await flushMicrotasks();
  assert.ok(pendingUserSearch);

  // Stale refresh /records resolves after user search was submitted: must be ignored,
  // while refresh still finishes cleanly and restores status.
  pendingRefreshRecords.resolve(jsonResponse(makeRecords(["Stale refresh record"])));
  await flushMicrotasks();
  assert.equal(element("refresh").disabled, false);
  assert.notEqual(element("status").textContent, "正在刷新…");
  assert.match(element("status").textContent, /^已读取最新进度/);

  pendingUserSearch.resolve(jsonResponse(makeRecords(["TS result"])));
  await flushMicrotasks();
  assert.match(element("records").innerHTML, /TS result/);
  assert.doesNotMatch(element("records").innerHTML, /Stale refresh record/);
});

test("switching workspace during an in-flight refresh drops stale data and reloads the selected workspace", async () => {
  let pendingWsASnapshot = null;
  let wsASnapshots = 0;

  const { element } = mountApp(url => {
    if (url.endsWith("/api/workspaces")) {
      return Promise.resolve(jsonResponse({
        workspaces: [
          { workspace_id: "ws_a", label: "Workspace A" },
          { workspace_id: "ws_b", label: "Workspace B" },
        ],
        default_workspace: "ws_a",
      }));
    }
    if (url.includes("/api/workspace/ws_a/snapshot")) {
      wsASnapshots++;
      if (wsASnapshots === 1) {
        return Promise.resolve(jsonResponse(makeSnapshot("ws_a", "Node A1", "job_1")));
      }
      pendingWsASnapshot = deferred();
      return pendingWsASnapshot.promise;
    }
    if (url.includes("/api/workspace/ws_b/snapshot")) {
      return Promise.resolve(jsonResponse(makeSnapshot("ws_b", "Node B1", "job_9")));
    }
    if (url.includes("/api/workspace/ws_a/records")) {
      return Promise.resolve(jsonResponse(makeRecords(["Record A"])));
    }
    if (url.includes("/api/workspace/ws_b/records")) {
      return Promise.resolve(jsonResponse(makeRecords(["Record B"])));
    }
    throw new Error(`Unexpected request: ${url}`);
  });

  await flushMicrotasks();
  assert.match(element("progress").innerHTML, /Node A1/);

  // Start another refresh on ws_a and switch to ws_b before it resolves.
  element("refresh").onclick();
  await flushMicrotasks();
  assert.ok(pendingWsASnapshot);

  element("workspace").value = "ws_b";
  element("workspace").onchange();
  await flushMicrotasks();

  // Resolve stale ws_a snapshot: must be ignored and trigger ws_b refresh.
  pendingWsASnapshot.resolve(jsonResponse(makeSnapshot("ws_a", "Stale A2", "job_2")));
  await flushMicrotasks();

  assert.match(element("progress").innerHTML, /Node B1/);
  assert.doesNotMatch(element("progress").innerHTML, /Stale A2/);
  assert.match(element("jobs").innerHTML, /job_9/);
  assert.match(element("records").innerHTML, /Record B/);
  assert.equal(element("refresh").disabled, false);
  assert.match(element("status").textContent, /^已读取最新进度/);
});
