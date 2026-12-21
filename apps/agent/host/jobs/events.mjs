import { lstat, readFile, readdir, realpath } from "node:fs/promises";
import { join } from "node:path";
import { validate_workspace_manifest } from "../workspace.mjs";
import bindingSchema from "../../../../contracts/monitor/jobs/binding.schema.json" with { type: "json" };
import eventSchema from "../../../../contracts/monitor/jobs/event.schema.json" with { type: "json" };
import { Value } from "../../runtime/typebox.mjs";
const MONITOR_ID = /^monitor_[1-9][0-9]*$/u;
const MONITOR_EVENT_ID = /^event_[1-9][0-9]*$/u;

const MAX_MONITOR_FILES = 50_000;

export function createJobEvents({ listWorkspaces, clients, epoch, onMonitorChange = () => {} }) {
  const monitorFiles = new Map();
  // Event files are durable and may outlive the in-memory marker cache. Keep
  // one append-only watermark per registration so cache eviction cannot turn
  // old files into new notifications on the next poll.
  const monitorWatermarks = new Map();
  let monitorSequence = 0, polling = false, closed = false;
  function rememberMonitorFile(path, marker) {
    if (monitorFiles.has(path)) monitorFiles.delete(path);
    monitorFiles.set(path, marker);
    while (monitorFiles.size > MAX_MONITOR_FILES) {
      const oldest = monitorFiles.keys().next().value;
      monitorFiles.delete(oldest);
    }
  }
  async function scanMonitorFiles({ notify = true } = {}) {
    if (polling || closed) return;
    polling = true;
    const seenPaths = new Set();
    const seenRegistrations = new Set();
    const skippedPrefixes = [];
    let scanCompleted = false;
    try {
      for (const project of await listWorkspaces()) {
        const identity = await monitorWorkspaceIdentity(project);
        if (!identity) continue;
        const root = join(project.root, "operations", "monitors");
        if (!await isPhysicalDirectory(root)) continue;
        let registrations;
        try { registrations = await readdir(root, { withFileTypes: true }); } catch (error) {
          if (error?.code !== "ENOENT") {
            skippedPrefixes.push(`${root}/`);
            process.stderr.write(`CoRAgent Host: failed to list monitors in ${root}: ${error?.message || error}\n`);
          }
          continue;
        }
        for (const registration of registrations) {
          if (!registration.isDirectory() || !MONITOR_ID.test(registration.name)) continue;
          const registrationRoot = join(root, registration.name);
          if (!await isPhysicalDirectory(registrationRoot)) continue;
          const registrationPath = join(registrationRoot, "binding.json");
          if (!await isPhysicalFile(registrationPath)) continue;
          let binding;
          try { binding = JSON.parse(await readFile(registrationPath, "utf8")); } catch (error) {
            if (error?.code !== "ENOENT") {
              skippedPrefixes.push(`${registrationRoot}/`);
              process.stderr.write(`CoRAgent Host: skipping unreadable monitor binding ${registrationPath}: ${error?.message || error}\n`);
            }
            continue;
          }
          if (!validMonitorBinding(binding, registration.name, identity)) continue;
          seenRegistrations.add(registrationRoot);
          const bindingMarker = [identity.route, identity.canonical, binding.job_id,
            binding.job_digest, binding.node_id, binding.node_revision, binding.user_task_id, binding.session_id, binding.wake_policy, binding.notify_policy].map((value) => JSON.stringify(value)).join(":");
          const watermark = monitorWatermarks.get(registrationRoot);
          const eventsRoot = join(registrationRoot, "events");
          if (!await isPhysicalDirectory(eventsRoot)) continue;
          let entries;
          try { entries = await readdir(eventsRoot, { withFileTypes: true }); } catch (error) {
            if (error?.code !== "ENOENT") {
              skippedPrefixes.push(`${eventsRoot}/`);
              process.stderr.write(`CoRAgent Host: failed to list monitor events in ${eventsRoot}: ${error?.message || error}\n`);
            }
            continue;
          }
          const orderedEntries = [];
          for (const entry of entries) {
            if (!entry.isFile() || !entry.name.endsWith(".json")) continue;
            const eventId = entry.name.slice(0, -5);
            if (!MONITOR_EVENT_ID.test(eventId)) continue;
            orderedEntries.push({ entry, eventId, eventOrdinal: BigInt(eventId.slice("event_".length)) });
          }
          orderedEntries.sort((a, b) => (a.eventOrdinal < b.eventOrdinal ? -1 : a.eventOrdinal > b.eventOrdinal ? 1 : 0));
          let sawGap = false;
          for (const { entry, eventId, eventOrdinal } of orderedEntries) {
            const path = join(eventsRoot, entry.name);
            const info = await physicalFileInfo(path);
            if (!info) {
              sawGap = true;
              continue;
            }
            seenPaths.add(path);
            const marker = `${info.dev}:${info.ino}:${info.size}:${info.mtimeMs}:${bindingMarker}`;
            if (monitorFiles.get(path) === marker) {
              rememberMonitorFile(path, marker);
              continue;
            }
            if (watermark?.bindingMarker === bindingMarker
              && !monitorFiles.has(path) && eventOrdinal <= watermark.maxEventId) continue;
            let event;
            try { event = JSON.parse(await readFile(path, "utf8")); } catch (error) {
              sawGap = true;
              if (error?.code !== "ENOENT") process.stderr.write(`CoRAgent Host: skipping unreadable monitor event ${path}: ${error?.message || error}\n`);
              continue;
            }
            // A workspace can contain hand-written or stale monitor files.
            // Do not relay them to Phone clients unless the file, registration,
            // and workspace identity all agree.
            if (!validMonitorEvent(event, eventId, registration.name, identity, binding)) {
              sawGap = true;
              continue;
            }
            rememberMonitorFile(path, marker);
            if (!sawGap) {
              const currentWatermark = monitorWatermarks.get(registrationRoot);
              monitorWatermarks.set(registrationRoot, {
                bindingMarker,
                maxEventId: currentWatermark?.bindingMarker === bindingMarker
                  ? (eventOrdinal > currentWatermark.maxEventId ? eventOrdinal : currentWatermark.maxEventId)
                  : eventOrdinal,
              });
            }
            if (!notify) continue;
            const params = { workspace_id: project.workspace_id, epoch, sequence: ++monitorSequence, event };
            for (const client of clients) if (client.monitorWorkspaces.has(project.workspace_id)) {
              try { client.peer.notify("monitor/event", params); } catch { client.peer.close(); }
            }
            onMonitorChange(project.workspace_id, {
              kind: "job",
              event_id: event.event_id,
              session_id: event.session_id,
              user_task_id: event.user_task_id ?? null,
              job_id: event.job_id,
              state: event.state,
              updated_at: event.observed_at || new Date().toISOString(),
            });
          }
        }
      }
      scanCompleted = true;
    } finally {
      if (scanCompleted) {
        for (const cachedPath of monitorFiles.keys()) {
          if (seenPaths.has(cachedPath)) continue;
          if (skippedPrefixes.some(prefix => cachedPath.startsWith(prefix))) continue;
          monitorFiles.delete(cachedPath);
        }
        for (const regRoot of monitorWatermarks.keys()) {
          if (seenRegistrations.has(regRoot)) continue;
          if (skippedPrefixes.some(prefix => `${regRoot}/`.startsWith(prefix) || regRoot.startsWith(prefix))) continue;
          monitorWatermarks.delete(regRoot);
        }
      }
      polling = false;
    }
  }

  async function pollMonitors() {
    return scanMonitorFiles();
  }
  return { scanMonitorFiles, pollMonitors, stop() { closed = true; } };
}

async function isPhysicalDirectory(path) {
  try {
    const info = await lstat(path);
    return info.isDirectory() && !info.isSymbolicLink() && await realpath(path) === path;
  } catch (error) {
    if (error?.code !== "ENOENT" && error?.code !== "ENOTDIR") {
      process.stderr.write(`CoRAgent Host: failed to stat directory ${path}: ${error?.message || error}\n`);
    }
    return false;
  }
}

async function isPhysicalFile(path) {
  try {
    const info = await lstat(path);
    return info.isFile() && !info.isSymbolicLink() && await realpath(path) === path;
  } catch (error) {
    if (error?.code !== "ENOENT" && error?.code !== "ENOTDIR") {
      process.stderr.write(`CoRAgent Host: failed to stat file ${path}: ${error?.message || error}\n`);
    }
    return false;
  }
}

async function physicalFileInfo(path) {
  try {
    const info = await lstat(path);
    if (!info.isFile() || info.isSymbolicLink() || await realpath(path) !== path) return null;
    return info;
  } catch (error) {
    if (error?.code !== "ENOENT" && error?.code !== "ENOTDIR") {
      process.stderr.write(`CoRAgent Host: failed to stat file ${path}: ${error?.message || error}\n`);
    }
    return null;
  }
}

async function monitorWorkspaceIdentity(project) {
  const manifestPath = join(project.root, "workspace_manifest.json");
  if (!await isPhysicalFile(manifestPath)) return null;
  try {
    const manifest = JSON.parse(await readFile(manifestPath, "utf8"));
    validate_workspace_manifest(manifest, project.root);
    if (manifest.state !== "ready") return null;
    const canonical = manifest.workspace_id;
    return { route: project.workspace_id, canonical };
  } catch (error) {
    if (error?.code !== "ENOENT") {
      process.stderr.write(`CoRAgent Host: skipping workspace manifest ${manifestPath}: ${error?.message || error}\n`);
    }
    return null;
  }
}

function validMonitorBinding(binding, monitorId, identity) {
  return Value.Check(bindingSchema, binding)
    && binding.monitor_id === monitorId
    && binding.workspace_id === identity.canonical;
}

function validMonitorEvent(event, eventId, monitorId, identity, binding) {
  return Value.Check(eventSchema, event)
    && event.event_id === eventId
    && event.monitor_id === monitorId
    && event.workspace_id === identity.canonical
    && ["job_id", "job_digest", "node_id", "node_revision", "user_task_id", "session_id", "wake_policy", "notify_policy"]
      .every(key => event[key] === binding[key]);
}
