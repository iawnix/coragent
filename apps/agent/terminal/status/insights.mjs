import { stripVTControlCharacters, isDeepStrictEqual } from "node:util";
import { taskStateLabel } from "../commands/monitor.mjs";

const clean = value => stripVTControlCharacters(String(value ?? "")).replace(/[\x00-\x1f\x7f-\x9f]/gu, " ");
const labels = { "pi.run": "Agent", "pi.generation": "Model", "pi.compaction": "Compaction", "pi.tool": "Tool" };
const taskName = task => labels[task.kind] || clean(task.kind);
const time = value => Number.isFinite(value) ? new Date(value).toLocaleTimeString() : "unknown";
const stale = value => !value || !Number.isFinite(Date.parse(value.updated_at)) || Date.now() - Date.parse(value.updated_at) > 30_000;

export function runtimeSummary(runtime, view, error) {
  if (error || stale(runtime)) return "Status unavailable · /tasks to refresh";
  if (view?.docs?.["pi.live"]?.compactionFailure) return "Compaction failed · /compact to retry";
  if (runtime.counts.blocked) return "Needs attention · /tasks";
  if (view?.failure && !view.docs?.["pi.live"]?.run) return `${clean(view.failure.summary)} · /tasks`;
  if (runtime.tasks.some(task => task.kind === "pi.compaction")) return "Compacting context";
  if (runtime.counts.sleeping && !runtime.counts.running) {
    const until = Math.min(...runtime.tasks.filter(task => task.state === "sleeping").map(task => task.until));
    return `Waiting · next check ${time(until)}`;
  }
  if (runtime.counts.running || runtime.counts.ready) return "Running";
  if (runtime.counts.waiting) return "Waiting for tasks";
  return runtime.scheduling === "paused" ? "Paused" : "Idle";
}

export function createSessionInsights({ theme, truncateToWidth, wrapTextWithAnsi,
  monochrome = process.env.TERM === "dumb" || "NO_COLOR" in process.env }) {
  let state = {};
  let revision = 0, sidebarCache;
  const fit = (text, width) => truncateToWidth(text, Math.max(1, width));
  const color = (name, text) => monochrome ? text : theme.fg(name, text);
  const taskLines = task => [
    `${taskName(task)} #${task.id}: ${task.state}${task.reason ? ` (${task.reason})` : ""}`,
    ...(task.restarts ? [`Restarts: ${task.restarts}`] : []),
    ...(task.state === "sleeping" ? [`Next check: ${time(task.until)}`] : []),
    ...(task.waiting_on?.length ? [`Waiting for: ${task.waiting_on.join(", ")}`] : []),
    ...(task.retryable ? [`Retry: /retry ${task.id}`] : []),
  ];
  return {
    update(value) {
      // The sidebar uses failure and active-run metadata, never the streaming transcript.
      if (value.view) value = { ...value, view: { failure: value.view.failure,
        docs: { "pi.live": {
          compactionFailure: value.view.docs?.["pi.live"]?.compactionFailure,
          run: Boolean(value.view.docs?.["pi.live"]?.run),
        } } } };
      const changed = Object.entries(value).some(([key, item]) => !isDeepStrictEqual(state[key], item));
      state = { ...state, ...value };
      if (changed) revision++;
      return changed;
    },
    hasActiveContent() {
      const { monitor, runtime } = state;
      const monitorUnavailable = Boolean(state.monitorError) || stale(monitor);
      if (state.monitorError || state.runtimeError) return true;
      if (!monitorUnavailable) {
        if (monitor?.task) return true;
        if ((monitor?.jobs?.counts?.running ?? 0) > 0 || (monitor?.jobs?.counts?.queued ?? 0) > 0 || (monitor?.jobs?.counts?.unknown ?? 0) > 0) return true;
      }
      if (!stale(runtime)) {
        if (runtime?.counts?.blocked || runtime?.tasks?.some(task => task.retryable)) return true;
      }
      return Boolean(state.view?.failure && !state.view?.docs?.["pi.live"]?.run)
        || Boolean(state.view?.docs?.["pi.live"]?.compactionFailure);
    },
    activity: { invalidate() {}, render(width) {
      const summary = runtimeSummary(state.runtime, state.view, state.runtimeError);
      if (summary === "Idle") return [];
      return [fit(` ${color("muted", `Session: ${summary}`)}`, width)];
    } },
    sidebar: { invalidate() { sidebarCache = undefined; }, render(width) {
      const { monitor, research, runtime } = state;
      const key = `${width}:${revision}:${stale(monitor)}:${stale(runtime)}`;
      if (sidebarCache?.key === key) return sidebarCache.lines;
      const monitorUnavailable = state.monitorError || stale(monitor);
      const task = !monitorUnavailable && monitor.task;
      const brief = !state.researchError && research?.result;
      // A previous task's research must never become the new task's conclusion.
      const sameTask = task && research?.task?.user_task_id === task.user_task_id;
      const focus = new Set(sameTask ? [...(brief?.scope?.focus_node_ids || []), ...(brief?.scope?.entry_node_ids || [])] : []);
      const questions = (brief?.findings || []).filter(item => item.kind === "node" && focus.has(item.ref));
      const summary = runtimeSummary(runtime, state.view, state.runtimeError);
      const running = monitor?.jobs?.counts?.running ?? 0;
      const queued = monitor?.jobs?.counts?.queued ?? 0;
      const unknown = monitor?.jobs?.counts?.unknown ?? 0;
      const retryable = !state.runtimeError && !stale(runtime) ? runtime.tasks.filter(item => item.retryable).slice(0, 2) : [];
      const rows = [
        { text: "Research & Jobs", tone: "accent" },
        ...(summary !== "Idle" ? [{ text: summary, tone: "muted" }] : []),
        { text: "" },
        ...(monitorUnavailable
          ? [{ text: "Monitor unavailable", tone: "warning" }]
          : task
            ? [
              { text: `${clean(task.title)} · ${taskStateLabel(task.state)}`, tone: "text" },
              ...(task.progress?.summary ? [{ text: clean(task.progress.summary).slice(0, 240), tone: "muted" }] : []),
              ...(task.reason ? [{ text: clean(task.reason).slice(0, 160), tone: "warning" }] : []),
              ...(task.next_action ? [{ text: `Next: ${clean(task.next_action).slice(0, 200)}`, tone: "muted" }] : []),
            ]
            : [{ text: "No active task", tone: "muted" }]),
        ...(questions.length ? [{ text: "" }, ...questions.slice(0, 3).map(item => ({ text: `· ${clean(item.title || item.ref)}`, tone: "text" }))] : []),
        ...(state.researchError ? [{ text: "Research unavailable · /research", tone: "warning" }] : []),
        { text: "" },
        ...(monitorUnavailable
          ? [{ text: "Jobs unavailable", tone: "warning" }]
          : [
            {
              text: unknown > 0
                ? `Jobs: ${running} running · ${queued} queued · ${unknown} unknown`
                : `Jobs: ${running} running · ${queued} queued`,
              tone: running || queued || unknown ? "text" : "muted",
            },
            ...(monitor.jobs?.active || []).slice(0, 4).map(job => ({ text: `  ${clean(job.job_id)} · ${clean(job.state)}`, tone: "muted" })),
            ...((monitor.jobs?.active_omitted || (monitor.jobs?.active || []).length > 4) ? [{ text: "  More: /monitor jobs", tone: "muted" }] : []),
          ]),
        ...(retryable.length ? [{ text: "" }, ...retryable.flatMap(taskLines).map(text => ({ text, tone: "warning" }))] : []),
        ...(task && (["paused", "blocked", "partial"].includes(task.state) || task.execution_recovery?.state === "attention_required")
          ? [{ text: "" }, { text: `Resume: /monitor task resume ${task.user_task_id}`, tone: "accent" }] : []),
        { text: "" },
        { text: "/sidebar off to hide", tone: "dim" },
      ];
      const border = color("borderMuted", "│");
      const contentWidth = Math.max(1, width - 3);
      const lines = rows.flatMap(({ text, tone }) => {
        if (!text) return [fit(`${border} `, width)];
        return wrapTextWithAnsi(clean(text), contentWidth)
          .map(line => fit(`${border} ${tone && tone !== "text" ? color(tone, line) : line}`, width));
      });
      sidebarCache = { key, lines }; return lines;
    } },
    details() {
      const { runtime, view } = state;
      const failed = view?.docs?.["pi.live"]?.compactionFailure;
      return [runtimeSummary(runtime, view, state.runtimeError),
        ...(state.runtimeError ? [clean(state.runtimeError)] : []),
        ...(failed ? [`Compaction: ${clean(failed.error || failed.reason)}`, "Retry compaction: /compact"] : []),
        ...(view?.failure ? [clean(view.failure.detail)] : []), "",
        ...(!state.runtimeError && !stale(runtime) ? [
          `Queued inputs: ${runtime.queued_inputs}`, ...runtime.tasks.flatMap(task => [...taskLines(task), ""]),
          ...(runtime.omitted ? [`${runtime.omitted} more tasks; retryable tasks are listed first.`] : []),
        ] : []),
        "Research task controls: /monitor", "Retry only tasks paused at the restart limit: /retry",
      ].join("\n");
    },
  };
}
