import { timingSafeEqual } from "node:crypto";
import { JOB_EVENT_IDS_LIMIT } from "../../contracts/monitor.mjs";

export const JOB_ADMISSION_SERVICE_ID = "coragent.job-admission";
const fail = (code, message) => Object.assign(new Error(`${code}: ${message}`), { code });

/** Assess durable delivery identity outside Pi commits. Only authenticated producers reach admission. */
export function createJobAdmission({ admission, queryKernel, sessionId, producerToken, taskController }) {
  if (!taskController || !["prepareJobEvents", "validateConsumption", "assertExecutionAllowed", "completeJobEventConsumption"]
    .every(name => typeof taskController[name] === "function")) {
    throw new TypeError("Job event admission requires Task Controller policy");
  }
  function authenticate(token) {
    const expected = Buffer.from(producerToken || "");
    const actual = Buffer.from(typeof token === "string" ? token : "");
    if (!expected.length || actual.length !== expected.length || !timingSafeEqual(actual, expected)) {
      throw fail("internal_producer_required", "Internal admission requires the supervised producer identity");
    }
  }
  const assess = async id => {
    const result = await queryKernel.execute_command("job_manager_assess", { event_id: id, session_id: sessionId });
    if (typeof result?.admitted !== "boolean" || !result.delivery_token) {
      throw fail("invalid_job_event_assessment", "Invalid Job Manager assessment");
    }
    return result;
  };
  async function assessEvents(ids) {
    // The local query worker is serial and bounded. A valid event batch can
    // exceed its pending-request limit without needing concurrent requests.
    const events = [];
    for (const id of ids) events.push(await assess(id));
    return events;
  }
  function verifyEventBasis(origin, events) {
    const expected = origin?.admission_basis?.events;
    const actual = Object.fromEntries(events.map(event => [event.event_id, event.delivery_token]));
    const expectedKeys = expected && Object.keys(expected).sort();
    const actualKeys = Object.keys(actual).sort();
    if (!expected || expectedKeys.length !== actualKeys.length
      || expectedKeys.some((id, index) => id !== actualKeys[index] || expected[id] !== actual[id])) {
      throw fail("job_event_identity_changed", "Job event delivery identity changed after admission; keep the outbox pending and reassess");
    }
    return actual;
  }
  function eventIdentity(ids) {
    if (!Array.isArray(ids) || !ids.length || ids.length > JOB_EVENT_IDS_LIMIT || ids.some(id => typeof id !== "string" || !/^event_[1-9][0-9]*$/u.test(id))) {
      throw fail("invalid_job_events", "Job Manager input requires structured eventIds");
    }
    return { event_ids: [...new Set(ids)].sort() };
  }
  const response = async action => {
    try { return await action(); }
    catch (error) {
      const detail = { code: error.code || "internal_admission_failed", message: error.message };
      if (error.code === "task_events_pending") return { accepted: true, pending: true, deferred: detail };
      if (["task_paused", "task_blocked", "task_execution_recovery"].includes(error.code)) {
        return { accepted: false, pending: true, deferred: detail, error: detail };
      }
      return { accepted: false, error: detail };
    }
  };
  const accepted = record => ({ accepted: true, operation_id: String(record.id) });
  const MAX_PRECONSUMPTION_RETRIES = 3;
  const attemptRequestId = (requestId, attempt) => attempt === 0 ? requestId : `${requestId}:retry:${attempt}`;
  const retryablePreConsumption = record => record?.status === "unanswered"
    && typeof record.detail === "string"
    && (record.detail.includes("job_event_identity_changed") || record.detail.includes("job_events_paused"));

  async function submitBatch(submitRequestId, identity, events, prepared, context) {
    const active = prepared.events;
    const basis = { events: Object.fromEntries(events.map(event => [event.event_id, event.delivery_token])),
      task_owners: active.map(event => event.event.user_task_id ?? null), ...prepared.basis };
    await admission.submitInternal({ requestId: submitRequestId, producer: "job_manager", identity, basis,
      content: active.map(event => wakeMessage(event.event)).join("\n\n"), whenBusy: "reject" }, context);
    return admission.status(submitRequestId, context);
  }

  async function jobEventResult(requestId, record, attempt, identity, context) {
    const origin = await admission.origin(record, context);
    if (origin?.consumption || origin?.successor_consumption) {
      await taskController.completeJobEventConsumption(record, context);
      return { ...accepted(record), consumed: true };
    }
    if (record.status === "unanswered") {
      const events = await assessEvents(identity.event_ids);
      if (events.some(event => !event.obsolete && !event.admitted)) {
        return { accepted: false, pending: true, assessments: events,
          error: { code: "job_events_paused", message: "Automatic delivery is paused; events remain pending" } };
      }
      const prepared = await taskController.prepareJobEvents(events.filter(event => event.admitted), context);
      if (prepared.deferred) return { ...accepted(record), pending: true, deferred: prepared.deferred };
      if (!prepared.events.length) return { accepted: true, skipped: true };
      if (retryablePreConsumption(record) && attempt < MAX_PRECONSUMPTION_RETRIES) {
        const nextRecord = await submitBatch(attemptRequestId(requestId, attempt + 1), identity, events, prepared, context);
        return jobEventResult(requestId, nextRecord, attempt + 1, identity, context);
      }
      return { ...accepted(record), pending: true };
    }
    return { ...accepted(record), pending: true };
  }
  return {
    admit: ({ requestId, eventIds, token, mode }, context) => response(async () => {
      authenticate(token);
      if (mode !== "next_run") throw fail("invalid_job_event_mode", "Job Manager admission requires mode=next_run");
      const identity = eventIdentity(eventIds);
      const existing = await admission.recoverInternal(requestId, "job_manager", identity, context);
      if (existing) {
        let latest = existing;
        let attempt = 0;
        while (attempt < MAX_PRECONSUMPTION_RETRIES) {
          const origin = await admission.origin(latest, context);
          if (origin?.consumption || origin?.successor_consumption) break;
          const next = await admission.recoverInternal(attemptRequestId(requestId, attempt + 1), "job_manager", identity, context);
          if (!next) break;
          latest = next;
          attempt += 1;
        }
        return jobEventResult(requestId, latest, attempt, identity, context);
      }
      const events = await assessEvents(identity.event_ids);
      if (events.some(event => !event.obsolete && !event.admitted)) {
        return { accepted: false, pending: true, assessments: events,
          error: { code: "job_events_paused", message: "Automatic delivery is paused; events remain pending" } };
      }
      const prepared = await taskController.prepareJobEvents(events.filter(event => event.admitted), context);
      if (prepared.deferred) return { accepted: true, pending: true, deferred: prepared.deferred };
      if (!prepared.events.length) return { accepted: true, skipped: true };
      const record = await submitBatch(requestId, identity, events, prepared, context);
      return jobEventResult(requestId, record, 0, identity, context);
    }),
    // Called before first model consumption. The evidence belongs to the
    // submission and survives generation-task changes and Worker recovery.
    async validateConsumption(record, origin, api, context) {
      if (origin.consumption) {
        await taskController.assertExecutionAllowed(record, origin, context);
        await taskController.completeJobEventConsumption(record, context);
        return;
      }
      let basis;
      if (origin.producer === "job_manager") {
        const events = await assessEvents(origin.identity.event_ids);
        const active = events.filter(event => !event.obsolete);
        if (active.some(event => !event.admitted)) throw fail("job_events_paused", "Automatic event delivery was paused");
        if (!active.length) {
          throw fail("job_event_superseded", "Job Manager input is no longer eligible in the delivery outbox");
        }
        basis = verifyEventBasis(origin, events);
      } else { throw fail("invalid_producer", "This route accepts only Job Manager inputs"); }
      await taskController.validateConsumption(record, origin, context, basis);
      await taskController.completeJobEventConsumption(record, context);
    },
  };
}

export function wakeMessage(event) {
  return ["A compute monitor event requires attention.", `event_id=${event.event_id}`, `monitor_id=${event.monitor_id}`,
    `job_id=${event.job_id}`, event.node_id ? `node_id=${event.node_id}` : undefined, `state=${event.state}`, event.status?.reason ? `reason=${event.status.reason}` : undefined,
    `program_status=${event.program_status || "unknown"}`, event.error_class ? `error_class=${event.error_class}` : undefined,
    "Read research_read and inspect the Job result before deciding what to do.",
    "Use job_status, job_collect, or job_reconcile to reconcile status. Collect available files even on failure. Inspect output_dir and artifact_index before retrying. Check scientific evidence before publishing a research result.",
  ].filter(Boolean).join("\n");
}
