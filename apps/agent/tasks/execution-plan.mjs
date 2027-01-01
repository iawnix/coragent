import { resolveTaskSelection } from "./execution-selection.mjs";
import { executionAcceptance, newExecutionAcceptance, workflowPolicy } from "./workflow-policy.mjs";

const key = target => `${target.platform}/${target.scheduler_entry}`;
const fail = message => { throw Object.assign(new Error(message), { code: "execution_plan_invalid" }); };

export function executionLimits(policy) {
  return { max_in_flight: policy?.max_in_flight ?? null, max_attempts: policy?.max_attempts ?? null,
    max_retries_per_work: policy?.max_retries_per_work ?? null };
}

export function validateExecutionLimits(limits) {
  if (!limits || typeof limits !== "object" || Array.isArray(limits) || !Object.keys(limits).length)
    fail("Supply at least one execution limit; null explicitly removes that limit");
  for (const [key, value] of Object.entries(limits)) {
    if (!Object.hasOwn(executionLimits(null), key) || value !== null && (!Number.isSafeInteger(value)
      || value < (key === "max_retries_per_work" ? 0 : 1)))
      fail("Invalid execution limit: " + key);
  }
  return { ...limits };
}

export function projectExecutionUsage(task, jobs) {
  const inFlight = jobs.filter(job => !["succeeded", "failed", "timed_out", "cancelled"].includes(job.state)
    || job.execution_conflict);
  return { limits: executionLimits(task.execution_policy), jobs_created: jobs.length,
    in_flight: inFlight.length, in_flight_job_ids: inFlight.map(job => job.job_id) };
}

const terminalJobStates = new Set(["succeeded", "failed", "timed_out", "cancelled"]);
const collectionFailureCodes = new Set(["permission", "transport"]);

function settledTerminalFailure(job) {
  if (!terminalJobStates.has(job?.state) || job?.state === "succeeded") return false;
  if (job.execution_conflict || job.collection_state === "not_collected") return false;
  if (job.collection_state === "complete") return true;
  if (job.collection_state !== "partial" || !Array.isArray(job.output_validation?.errors)
      || !job.output_validation.errors.length) return false;
  return job.output_validation.errors.every(error => error && typeof error.error === "string"
    && !collectionFailureCodes.has(error.error));
}

function pendingWorkReason(job) {
  if (!job) return { reason: "ready", action: "validate the input and proceed, or revise unsubmitted work with set_execution_plan and execution_plan.withdrawal if preflight failed" };
  if (job.execution_conflict) return { reason: "execution conflict", action: "reconcile this Job" };
  if (!terminalJobStates.has(job.state)) return { reason: `Job is ${job.state}`, action: "wait for the Job to reach a terminal state" };
  if (job.collection_state === "not_collected") return { reason: "terminal Job has not been collected", action: "collect this Job" };
  if (job.collection_state === "partial") {
    const errors = Array.isArray(job.output_validation?.errors) ? job.output_validation.errors : [];
    const hasCollectionError = errors.some(error => collectionFailureCodes.has(error?.error));
    return { reason: hasCollectionError ? "Job collection has transport or permission errors" : "Job collection is incomplete",
      action: "retry collection or reconcile this Job" };
  }
  return { reason: "Job is awaiting validation", action: "assess the collected evidence and complete_execution_item or reject_execution_item" };
}

// A rejection settles only the reviewed collection. It never grants a handoff.
function reviewedNegative(item, job) {
  return Boolean(item.rejection?.receipt_id && job?.state === "succeeded"
    && job.collection_state === "complete" && !job.execution_conflict
    && item.rejection.job_id === job.job_id && item.rejection.receipt_id === job.latest_result_receipt_ref);
}

export function pendingExecutionWork(task, jobs) {
  if (!task?.execution_plan?.items?.length) return [];
  const byId = new Map(task.execution_plan.items.map(item => [item.id, item]));
  return task.execution_plan.items.flatMap(item => {
    if (item.completion) return [];
    const job = jobs.findLast(row => row.execution_item?.id === item.id);
    if (reviewedNegative(item, job)) return [];
    if (job && !settledTerminalFailure(job)) {
      const detail = pendingWorkReason(job);
      return [{ item_id: item.id, job_id: job.job_id, state: job.state,
        collection_state: job.collection_state ?? null, ...detail }];
    }
    if (!job && (item.depends_on || []).every(id => byId.get(id)?.completion)) {
      return [{ item_id: item.id, job_id: null, state: "ready", collection_state: null,
        ...pendingWorkReason(null) }];
    }
    return [];
  });
}

/**
 * Return whether the current execution plan still contains work that can be
 * advanced without new user authorization. A scientific dead-end is not a
 * valid explanation while an item is running, waiting for collection, or
 * already ready after its dependencies have completed.
 */
export function hasPendingExecutionWork(task, jobs) {
  return pendingExecutionWork(task, jobs).length > 0;
}

export async function resolveTaskExecution(kernel, params, sources, previous = null) {
  const selection = await resolveTaskSelection(kernel, { ...params,
    execution_target: params.execution_target || (params.execution_intent && previous?.execution_target
      ? { platform: previous.execution_target.platform } : previous?.execution_target) },
  sources, previous?.execution_selection);
  const policy = await resolveExecutionPolicy(kernel, params.execution_policy, selection, sources);
  if (!params.execution_policy && previous?.execution_policy) {
    Object.assign(policy, executionLimits(previous.execution_policy));
  }
  return { selection, policy };
}

export async function resolveExecutionPolicy(kernel, policy, selection, sources) {
  const selections = policy ? await Promise.all(policy.placements.map(placement =>
    resolveTaskSelection(kernel, { execution_target: placement.target, execution_intent: placement.intent }, sources))) : [selection];
  if (new Set(selections.map(item => key(item.target))).size !== selections.length) fail("Duplicate policy placement");
  if (!selections.some(item => key(item.target) === key(selection.target))) fail("Default placement must be allowed by the policy");
  selections.sort((a, b) => Number(key(b.target) === key(selection.target)) - Number(key(a.target) === key(selection.target)));
  return { selections, ...executionLimits(policy),
    automatic_placement: policy?.automatic_placement ?? false };
}

export async function resolveExecutionPlan(kernel, draft, policy, previous, jobs, task) {
  workflowPolicy(task);
  for (const item of previous?.items || []) executionAcceptance(item.acceptance);
  const items = [], assigned = new Map(), assignedNodes = new Map();
  const previousItems = new Map((previous?.items || []).map(item => [item.id, item]));
  // Appending a new independent hypothesis should not require the model to
  // replay every already-submitted item byte-for-byte. Committed items remain
  // immutable and are restored server-side when omitted from the revision.
  const draftItems = [...(draft.items || [])];
  const draftIds = new Set(draftItems.map(item => item.id));
  const restoredIds = new Set();
  for (const item of previous?.items || []) {
    const committed = Boolean(item.completion || item.rejection)
      || jobs.some(job => job.execution_item?.id === item.id);
    if (committed && !draftIds.has(item.id)) {
      draftItems.push(item);
      draftIds.add(item.id);
      restoredIds.add(item.id);
    }
  }
  const fitsResources = (free, allocated, requested) => {
    const requestedGpus = requested.gpus || 0;
    const freeCpus = free?.cpus - allocated.cpus;
    const freeMem = free?.memory_mb - allocated.memory_mb;
    const freeGpus = Number.isFinite(free?.gpus) ? free.gpus - allocated.gpus : null;
    if (!(freeCpus >= requested.cpus && freeMem >= requested.memory_mb)) return null;
    if (requestedGpus > 0 && !(freeGpus !== null && freeGpus >= requestedGpus)) return null;
    return { free_cpus: freeCpus, free_gpus: freeGpus ?? 0 };
  };
  // Pre-account unsubmitted explicit-target items so auto-placement is invariant
  // to item ordering, while never double-counting completed or already-submitted
  // items whose resource usage is already reflected (or released) by the scheduler.
  const isCommittedItem = item => Boolean(previousItems.get(item.id)?.completion || previousItems.get(item.id)?.rejection)
    || jobs.some(job => job.execution_item?.id === item.id);
  const resolvedFixedSelections = new Map();
  for (const item of draftItems) {
    if (item.candidates || restoredIds.has(item.id)) continue;
    const selection = item.target
      ? await kernel.execute_command("job_resolve_target", { target: item.target }) : policy.selections[0];
    resolvedFixedSelections.set(item.id, selection);
    if (!isCommittedItem(item)) {
      const targetKey = key(selection.target);
      const allocated = assigned.get(targetKey) || { cpus: 0, memory_mb: 0, gpus: 0 };
      assigned.set(targetKey, {
        cpus: allocated.cpus + item.resources.cpus,
        memory_mb: allocated.memory_mb + item.resources.memory_mb,
        gpus: allocated.gpus + (item.resources.gpus || 0),
      });
    }
  }
  for (const item of draftItems) {
    const old = previousItems.get(item.id);
    if (restoredIds.has(item.id)) {
      // Preserve server-restored committed items verbatim (including automatic
      // placement selection and placement_reason) without re-normalizing them.
      if (!policy.selections.some(allowed => key(allowed.target) === key(old.selection.target)
        && allowed.route_digest === old.selection.route_digest)) fail("Item placement is outside the pinned policy");
      items.push({ ...old, completion: null });
      continue;
    }
    const committed = isCommittedItem(item);
    const acceptance = executionAcceptance(item.acceptance === undefined
      ? old ? old.acceptance : newExecutionAcceptance(task) : item.acceptance);
    let selection = resolvedFixedSelections.get(item.id) ?? policy.selections[0];
    let placement_reason = "Explicit placement or policy default";
    let selectedNodeKey = null;
    if (item.candidates) {
      if (!policy.automatic_placement || item.target || !item.backend) fail("Automatic placement requires permission, candidates and a software backend, without a fixed target");
      const previousItem = previous?.items.find(row => row.id === item.id);
      const resolvedCandidates = [];
      for (const target of item.candidates) {
        const resolved = await kernel.execute_command("job_resolve_target", { target });
        if (!policy.selections.some(allowed => key(allowed.target) === key(resolved.target)
          && allowed.route_digest === resolved.route_digest)) fail("Candidate is outside the pinned policy");
        resolvedCandidates.push(resolved);
      }
      if (previousItem && (previousItem.completion || previousItem.rejection
        || jobs.some(job => job.execution_item?.id === item.id))) {
        if (!resolvedCandidates.some(row => key(row.target) === key(previousItem.selection.target)))
          fail("Submitted items cannot be moved outside their candidate set");
        selection = previousItem.selection;
        placement_reason = previousItem.placement_reason;
      } else {
        const configured = await kernel.execute_command("job_platforms", {});
        const candidates = [];
        for (const resolved of resolvedCandidates) {
          const entry = configured.platforms[resolved.target.platform].schedulers[resolved.target.scheduler_entry];
          if (!entry.software.includes(item.backend)) continue;
          if (["cpus", "memory_mb", "gpus"].some(field => entry.limits?.[field] !== undefined
            && item.resources[field] > entry.limits[field])) continue;
          const observation = await kernel.execute_command("job_resources", { execution_target: resolved.target });
          if (!observation.available || observation.scheduler_observation?.paused
            || observation.scheduler_observation?.stale) continue;
          const allocated = assigned.get(key(resolved.target)) || { cpus: 0, memory_mb: 0, gpus: 0 };
          const targetFit = fitsResources(observation.free, allocated, item.resources);
          if (!targetFit) continue;
          const targetNodes = observation.scheduler_observation?.nodes;
          if (Array.isArray(targetNodes)) {
            const matchingNodes = [];
            for (const node of targetNodes) {
              if (!node || node.schedulable === false || node.online === false || node.held === true) continue;
              const nodeKey = `${key(resolved.target)}::${node.name}`;
              const nodeAllocated = assignedNodes.get(nodeKey) || { cpus: 0, memory_mb: 0, gpus: 0 };
              const fit = fitsResources(node.free, nodeAllocated, item.resources);
              if (fit) matchingNodes.push({ nodeKey, ...fit });
            }
            const requestedGpus = item.resources.gpus || 0;
            matchingNodes.sort((a, b) => (requestedGpus > 0 ? b.free_gpus - a.free_gpus : 0)
              || b.free_cpus - a.free_cpus
              || a.nodeKey.localeCompare(b.nodeKey));
            if (matchingNodes.length) {
              candidates.push({ resolved, observation, nodeKey: matchingNodes[0].nodeKey,
                free_cpus: matchingNodes[0].free_cpus, free_gpus: matchingNodes[0].free_gpus });
            }
            continue;
          }
          candidates.push({ resolved, observation, nodeKey: null, ...targetFit });
        }
        const requestedGpus = item.resources.gpus || 0;
        candidates.sort((a, b) => (requestedGpus > 0 ? b.free_gpus - a.free_gpus : 0)
          || b.free_cpus - a.free_cpus
          || key(a.resolved.target).localeCompare(key(b.resolved.target)));
        if (!candidates.length) fail("No permitted candidate has known sufficient resources and the required software binding");
        selection = candidates[0].resolved;
        selectedNodeKey = candidates[0].nodeKey;
        placement_reason = `Available capacity observed at ${candidates[0].observation.observed_at}; software ${item.backend} configured; preparation still verifies readiness`;
      }
    }
    if (!policy.selections.some(allowed => key(allowed.target) === key(selection.target)
      && allowed.route_digest === selection.route_digest)) fail("Item placement is outside the pinned policy");
    if (item.candidates && !committed) {
      const allocated = assigned.get(key(selection.target)) || { cpus: 0, memory_mb: 0, gpus: 0 };
      assigned.set(key(selection.target), { cpus: allocated.cpus + item.resources.cpus,
        memory_mb: allocated.memory_mb + item.resources.memory_mb,
        gpus: allocated.gpus + (item.resources.gpus || 0) });
      if (selectedNodeKey) {
        const nodeAllocated = assignedNodes.get(selectedNodeKey) || { cpus: 0, memory_mb: 0, gpus: 0 };
        assignedNodes.set(selectedNodeKey, { cpus: nodeAllocated.cpus + item.resources.cpus,
          memory_mb: nodeAllocated.memory_mb + item.resources.memory_mb,
          gpus: nodeAllocated.gpus + (item.resources.gpus || 0) });
      }
    }
    items.push({ id: item.id, work_id: item.work_id, selection, depends_on: item.depends_on || [],
      input_artifact_ids: item.input_artifact_ids || [], resources: item.resources,
      placement_reason, backend: item.backend ?? null, acceptance, completion: null });
  }
  if (new Set(items.map(item => item.id)).size !== items.length
    || new Set(items.map(item => item.work_id)).size !== items.length) fail("Item IDs and work IDs must be unique");
  // Kahn's traversal is linear and does not consume one JS stack frame per
  // dependency. Plan size is bounded by the request transport, not item count.
  const byId = new Map(items.map(item => [item.id, item]));
  const remaining = new Map(), dependents = new Map();
  for (const item of items) {
    const dependencies = new Set(item.depends_on);
    remaining.set(item.id, dependencies.size);
    for (const dependency of dependencies) {
      if (!byId.has(dependency)) fail("Unknown dependency: " + dependency);
      if (!dependents.has(dependency)) dependents.set(dependency, []);
      dependents.get(dependency).push(item.id);
    }
  }
  const ready = items.filter(item => remaining.get(item.id) === 0).map(item => item.id);
  for (let index = 0; index < ready.length; index++) {
    for (const id of dependents.get(ready[index]) || []) {
      remaining.set(id, remaining.get(id) - 1);
      if (remaining.get(id) === 0) ready.push(id);
    }
  }
  if (ready.length !== items.length) fail("Execution dependencies contain a cycle");
  const comparable = ({ completion, rejection, ...rest }) => JSON.stringify(rest);
  for (const old of previous?.items || []) {
    const current = byId.get(old.id);
    const submitted = jobs.some(job => job.execution_item?.id === old.id);
    if ((submitted || old.completion || old.rejection) && (!current || comparable(current) !== comparable(old))) {
      const reason = !current ? "removed" : "modified";
      fail(`Submitted or completed items cannot be changed or removed (item ${old.id} was ${reason}; do not modify submitted/completed items—omitted committed items are retained automatically)`);
    }
    if (current) current.completion = old.completion;
    if (current && old.rejection) current.rejection = old.rejection;
  }
  return { revision: (previous?.revision || 0) + 1, items };
}

export function executionItemContext(task, id) {
  if (!task.execution_selection) throw Object.assign(new Error(
    "Bind the task with task_update action=bind_execution before preparing or submitting a calculation"),
  { code: "execution_selection_required" });
  const pinned = selection => ({ target: selection.target, route_digest: selection.route_digest });
  const policy = executionLimits(task.execution_policy);
  if (!task.execution_plan) return { selection: pinned(task.execution_selection), policy };
  const item = task.execution_plan.items.find(row => row.id === id);
  if (!item) fail("Select an execution item before preparation or submission");
  executionAcceptance(item.acceptance);
  if (item.completion) fail("The execution item is already complete");
  const inputs = [...item.input_artifact_ids];
  for (const dependency of item.depends_on) {
    const predecessor = task.execution_plan.items.find(row => row.id === dependency);
    if (!predecessor.completion) fail("Dependency has not been collected and validated: " + dependency);
    inputs.push(...predecessor.completion.artifact_ids);
  }
  return { selection: pinned(item.selection), policy,
    item: { id: item.id, work_id: item.work_id, plan_revision: task.execution_plan.revision,
      input_artifact_ids: [...new Set(inputs)], resources: item.resources,
      ...(item.backend ? { backend: item.backend } : {}) } };
}

export function codingExecutionContext(task) {
  if (!task || !["active", "waiting"].includes(task.state)) return null;
  if (!task.execution_selection || task.execution_plan && !task.active_execution_item) return { unselected: true };
  return executionItemContext(task, task.active_execution_item);
}

export function projectExecutionPlan(task, jobs) {
  if (!task.execution_plan) return null;
  return { revision: task.execution_plan.revision, active_item_id: task.active_execution_item,
    items: task.execution_plan.items.map(item => {
      const job = jobs.findLast(row => row.execution_item?.id === item.id);
      return { id: item.id, target: item.selection.target, work_id: item.work_id,
        acceptance: executionAcceptance(item.acceptance),
        state: item.completion ? "succeeded" : reviewedNegative(item, job) ? "rejected" : job ? (job.state === "succeeded"
          ? job.collection_state === "complete" ? "validating" : "collecting" : job.state) : item.depends_on.some(id =>
          !task.execution_plan.items.find(row => row.id === id).completion) ? "blocked" : "ready",
        job_id: job?.job_id ?? null, collection_state: job?.collection_state ?? null };
    }) };
}
