import { createCoRAgentToolRenderers, sanitizeToolText } from "./renderers/tools.mjs";
import { enhanceMarkdown } from "./renderers/markdown-enhance.mjs";
import { createImageView } from "./images.mjs";

const sanitizeLine = value => sanitizeToolText(value ?? "").replace(/\n/gu, " ");
const isMonochrome = () => process.env.TERM === "dumb" || "NO_COLOR" in process.env;

export const messageText = content => typeof content === "string" ? content
  : (content || []).filter(part => part.type === "text").map(part => part.text).join("\n");

export function isRuntimeTaskContinuation(text) {
  const value = text.trim();
  return (value.startsWith('<runtime_task_continuation origin="runtime">') && value.endsWith("</runtime_task_continuation>"))
    || value.startsWith("Continue the existing authorized user task using the runtime task snapshot.")
    || value.startsWith("Recover only the final response for the existing completion proposal.");
}

function createUserMessage(text, { theme, wrapTextWithAnsi, visibleWidth, truncateToWidth }) {
  const cleanText = sanitizeToolText(text ?? "");
  return {
    invalidate() {},
    render(width) {
      if (!cleanText.trim()) return [];
      const mono = isMonochrome() || typeof theme?.bg !== "function";
      const innerWidth = Math.max(1, width - 4);
      const wrapped = cleanText.split("\n").flatMap(rawLine => {
        if (!rawLine) return [""];
        return wrapTextWithAnsi ? wrapTextWithAnsi(rawLine, innerWidth) : [rawLine];
      });
      return wrapped.map((segment, index) => {
        const prefix = index === 0 ? "❯ " : "  ";
        if (mono) {
          const line = ` ${prefix}${segment}`;
          return truncateToWidth ? truncateToWidth(line, width) : line;
        }
        const fitted = truncateToWidth ? truncateToWidth(segment, innerWidth) : segment;
        const pad = Math.max(0, innerWidth - (visibleWidth ? visibleWidth(fitted) : fitted.length));
        const styledPrefix = index === 0 ? theme.fg("accent", "❯ ") : "  ";
        const body = `${styledPrefix}${theme.fg("userMessageText", fitted)}${" ".repeat(pad)}`;
        return theme.bg("userMessageBg", ` ${body} `);
      });
    },
  };
}

function thinkingSummary(rawText, isStreaming) {
  const clean = sanitizeLine(rawText).replace(/\s+/gu, " ").trim();
  const count = clean.length >= 1000 ? `${(clean.length / 1000).toFixed(1)}k chars` : `${clean.length} chars`;
  if (isStreaming) {
    const tail = clean.length > 56 ? `…${clean.slice(-55)}` : clean;
    return tail ? `· Thinking  ${tail}` : "· Thinking…";
  }
  const preview = clean.length > 56 ? `${clean.slice(0, 55)}…` : clean;
  return preview ? `▸ Thinking (${count})  ${preview}` : `▸ Thinking (${count})`;
}

/** Presentation of public Durable views using public pi-tui components. */
export function createChatView({ components, theme, markdownTheme, requestRender }) {
  const { Text, Markdown, Container, wrapTextWithAnsi, visibleWidth, truncateToWidth } = components;
  let view = { entries: [], docs: {} }, expanded = false, rows = [];
  let results = new Map(), historyCache = new Map(), liveCache = new Map();
  let historyDirty = true, liveDirty = true, historyItems = [], liveItems = [];
  let historyLayout, renderedWidth, renderedLines;
  let scrollView, pendingAnchor;
  let toolSlots = new Map();
  const changedTools = new Set();
  let layouts = new WeakMap();
  const dirty = () => { historyDirty = liveDirty = true; renderedLines = undefined; };
  const toggled = new Map();
  const markdown = (text, isStreaming = false) => new Markdown(enhanceMarkdown(text, { isStreaming }), 1, 0, markdownTheme);
  const line = text => new Text(text, 1, 0);
  const images = (content, filename) => (Array.isArray(content) ? content : []).filter(block => block.type === "image")
    .map(block => createImageView({ components, theme, block, filename }));
  function card(name, id, args, result, partial, read) {
    const renderer = createCoRAgentToolRenderers(components, [name])[name];
    const state = {};
    const container = new Container();
    let previous;
    return { component: container, id, kind: "tool", revision: 0, refresh() {
      const current = read ? read() : { result, partial };
      const open = toggled.get(id) ?? expanded;
      if (previous && previous.result === current.result && previous.slot === current.slot
        && previous.partial === current.partial && previous.open === open) return false;
      // Running text is hidden in a collapsed card. Keep its latest source for
      // expansion, but do not rebuild a visually identical title on each chunk.
      if (previous && !open && !previous.open && current.partial && previous.partial
        && !current.result && !previous.result && Boolean(current.slot?.output) === Boolean(previous.slot?.output)) {
        previous = { ...current, open };
        return false;
      }
      previous = { ...current, open };
      const output = current.result || (current.slot?.output ? {
        content: [{ type: "text", text: current.slot.output }], details: current.slot.details,
      } : undefined);
      const context = { args, state, isPartial: current.partial, isError: output?.isError, durationMs: output?.durationMs };
      container.clear();
      container.addChild(renderer.renderCall(args, theme, context));
      if (output) {
        const rendered = renderer.renderResult(output, { expanded: open }, theme, context);
        if (open && rendered) container.addChild(rendered);
      }
      for (const image of images(output?.content, args?.path || `${name} result`)) container.addChild(image);
      this.revision++;
      return true;
    } };
  }
  function thinkingCard(id, text, isStreaming) {
    const open = toggled.get(id) ?? expanded;
    const container = new Container();
    const header = open
      ? `${theme.fg("muted", "▾ Thinking")}  ${theme.fg("accent", "▴")}`
      : `${theme.fg("muted", thinkingSummary(text, isStreaming))}  ${theme.fg("accent", "▾")}`;
    container.addChild(line(header));
    if (open) container.addChild(line(theme.fg("muted", sanitizeToolText(text))));
    return { component: container, id, kind: "thinking" };
  }
  function content(history) {
    const cache = history ? historyCache : liveCache;
    const live = view.docs["pi.live"] || {};
    const output = [], nextCache = new Map();
    const add = (key, signature, create, update) => {
      const previous = cache.get(key);
      let value = previous;
      if (!previous || previous.signature !== signature) {
        if (previous && update) { update(previous.component); previous.signature = signature; }
        else value = { key, signature, ...create() };
      }
      value.refresh?.();
      nextCache.set(key, value); output.push(value);
    };
    const assistant = (message, key, isStreaming = false) => {
      for (const [index, block] of (message.content || []).entries()) {
        if (block.type === "toolCall") {
          add(`tool:${block.id}`, block, () => card(block.name, block.id, block.arguments, undefined, true, () => {
            const result = results.get(block.id);
            return { result, slot: result ? undefined : toolSlots.get(block.id), partial: !result };
          }));
        } else if (block.type === "text" && block.text) add(`${key}:${index}:text`, JSON.stringify([block.text, isStreaming]), () => ({ component: markdown(block.text, isStreaming), kind: "assistant" }),
          component => component.setText(enhanceMarkdown(block.text, { isStreaming })));
        else if (block.type === "thinking" && block.thinking) {
          const id = `thinking:${key}:${index}`;
          const open = toggled.get(id) ?? expanded;
          add(id, JSON.stringify([block.thinking, isStreaming, open]), () => thinkingCard(id, block.thinking, isStreaming));
        } else if (block.type === "image") add(`${key}:${index}:image`, JSON.stringify(block),
          () => ({ component: createImageView({ components, theme, block }), kind: "assistant" }));
      }
      if (message.stopReason === "error" || message.errorMessage) add(`${key}:error`, message.errorMessage,
        () => ({ component: line(theme.fg("error", sanitizeLine(message.errorMessage || "Model request failed"))), kind: "meta" }));
    };
    if (history) for (const entry of view.entries) {
      if (entry.kind === "pi.compaction") {
        add(`compaction:${entry.id}`, "compacted", () => ({ component: line(theme.fg("muted", "── Context compacted ──")), kind: "meta" }));
        continue;
      }
      if (!["pi.user", "pi.assistant"].includes(entry.kind)) continue;
      for (const message of entry.model || []) {
        if (message.role === "assistant") assistant(message, String(entry.id));
        if (message.role !== "user") continue;
        const text = messageText(message.content);
        const id = `user:${entry.id}`;
        const open = toggled.get(id) ?? expanded;
        add(id, JSON.stringify([message.content, open, toggled.get(`monitor:${entry.id}`)]), () => {
          if (isRuntimeTaskContinuation(text)) return { component: line(theme.fg("muted", "↻ Continuing authorized task · internal runtime")), kind: "meta" };
          if (text.startsWith("A compute monitor event requires attention.")) {
            const fields = Object.fromEntries(text.split("\n").slice(1).flatMap(row => {
              const match = /^(event_id|job_id|state|reason|error_class)=(.*)$/u.exec(row);
              return match ? [[match[1], match[2]]] : [];
            }));
            return card("monitor", `monitor:${entry.id}`, fields, { content: [{ type: "text", text }], isError: fields.state === "failed" || Boolean(fields.error_class) }, false);
          }
          const skill = /<skill[^>]*name="([^"]+)"[^>]*>/u.exec(text);
          if (skill) {
            const component = new Container();
            component.addChild(line(theme.fg("muted", `[skill] ${sanitizeLine(skill[1])} ${open ? "▴" : "▾"}`)));
            if (open) component.addChild(markdown(text));
            return { component, id, kind: "tool" };
          }
          const component = new Container();
          if (text.trim()) component.addChild(createUserMessage(text, { theme, wrapTextWithAnsi, visibleWidth, truncateToWidth }));
          for (const image of images(message.content, "Attached image")) component.addChild(image);
          return { component, kind: "user" };
        });
      }
    }
    if (!history) {
      if (live.generation?.message) assistant(live.generation.message, "streaming", true);
      if (!live.run && view.failure) output.push({ component: line(theme.fg("error", `${sanitizeLine(view.failure.summary)}: ${sanitizeLine(view.failure.detail)}`)), kind: "meta" });
      if (live.compactionFailure) output.push({ component: line(theme.fg("error", `Compaction failed: ${sanitizeLine(live.compactionFailure.error || live.compactionFailure.reason)}`)), kind: "meta" });
      for (const item of view.docs["pi.inbox"]?.items || []) {
        if (item.mode === "write") continue;
        const text = messageText(item.content);
        output.push({ component: line(theme.fg("muted", `[${sanitizeLine(item.mode)}] ${isRuntimeTaskContinuation(text) ? "Continuing authorized task" : sanitizeLine(text)}`)), kind: "meta" });
      }
    }
    if (history) historyCache = nextCache; else liveCache = nextCache;
    return output;
  }
  const needsSpacer = (previousKind, currentKind, atTop) => {
    if (!previousKind) return atTop;
    const compact = new Set(["tool", "thinking", "meta"]);
    if (compact.has(previousKind) && compact.has(currentKind)) return false;
    return true;
  };
  function layout(items, width, offset = 0, previousKind = undefined) {
    const lines = [], positions = [];
    let lastKind = previousKind;
    for (const item of items) {
      let cached = layouts.get(item.component);
      if (!cached || cached.width !== width || cached.signature !== item.signature || cached.revision !== item.revision) {
        cached = { width, signature: item.signature, revision: item.revision, lines: item.component.render(width) };
        layouts.set(item.component, cached);
      }
      if (!cached.lines.length) continue;
      if (needsSpacer(lastKind, item.kind, offset === 0 && lines.length === 0)) lines.push("");
      const start = offset + lines.length;
      for (const renderedLine of cached.lines) lines.push(renderedLine);
      positions.push({ ...item, start, end: offset + lines.length });
      lastKind = item.kind;
    }
    return { lines, rows: positions, width, lastKind };
  }
  return {
    setScrollView(value) { scrollView = value; },
    update(value) {
      if (value.entries !== view.entries) {
        const nextResults = new Map();
        for (const entry of value.entries) for (const message of entry.model || []) {
          if (message.role === "toolResult") nextResults.set(message.toolCallId, message);
        }
        for (const id of new Set([...results.keys(), ...nextResults.keys()])) {
          if (results.get(id) !== nextResults.get(id)) changedTools.add(id);
        }
        results = nextResults;
        historyDirty = true;
      }
      const before = view.docs["pi.live"] || {}, after = value.docs["pi.live"] || {};
      if (after.tools !== before.tools) {
        for (const slot of [...toolSlots.values(), ...(after.tools || [])]) changedTools.add(slot.callId);
        toolSlots = new Map((after.tools || []).map(slot => [slot.callId, slot]));
      }
      if (after.generation?.message !== before.generation?.message || after.compactionFailure !== before.compactionFailure
        || Boolean(after.run) !== Boolean(before.run) || value.failure !== view.failure
        || value.docs["pi.inbox"]?.items !== view.docs["pi.inbox"]?.items) liveDirty = true;
      view = value;
      let cardsChanged = false;
      for (const id of changedTools) {
        if (historyCache.get(`tool:${id}`)?.refresh()) { historyLayout = undefined; cardsChanged = true; }
        if (liveCache.get(`tool:${id}`)?.refresh()) cardsChanged = true;
      }
      changedTools.clear();
      if (historyDirty || liveDirty || cardsChanged) { renderedLines = undefined; requestRender(); }
    },
    toggleTools() { expanded = !expanded; toggled.clear(); dirty(); requestRender(); },
    invalidate() {
      layouts = new WeakMap();
      for (const item of [...historyCache.values(), ...liveCache.values()]) item.component.invalidate?.();
      historyLayout = undefined; renderedLines = undefined;
    },
    render(width) {
      if (renderedLines && renderedWidth === width) return renderedLines;
      let anchor = pendingAnchor;
      pendingAnchor = undefined;
      if (!anchor && scrollView && !scrollView.isFollowingEnd) {
        const row = rows.find(item => item.key && item.end > scrollView.scrollTop);
        if (row) anchor = { key: row.key, offset: scrollView.scrollTop - row.start };
      }
      if (historyDirty) { historyItems = content(true); historyDirty = false; historyLayout = undefined; }
      if (liveDirty) { liveItems = content(false); liveDirty = false; }
      if (!historyLayout || historyLayout.width !== width) historyLayout = layout(historyItems, width);
      const tail = layout(liveItems, width, historyLayout.lines.length, historyLayout.lastKind);
      rows = [...historyLayout.rows, ...tail.rows];
      renderedWidth = width;
      renderedLines = historyLayout.lines.slice();
      for (const line of tail.lines) renderedLines.push(line);
      if (anchor && scrollView) {
        const row = rows.find(item => item.key === anchor.key);
        if (row) {
          scrollView.updateLayout(renderedLines.length, scrollView.viewportHeight, requestRender);
          scrollView.scrollTo(row.start + Math.min(anchor.offset, Math.max(0, row.end - row.start - 1)), { disableFollow: true });
        }
      }
      return renderedLines;
    },
    handleMouse(event) {
      if (event.type !== "click" || event.button !== "left") return;
      const row = rows.find(item => item.id && event.y >= item.start && event.y < item.end);
      if (!row) return;
      // An explicit expansion is a reading action, including at the live edge.
      if (scrollView) pendingAnchor = { key: row.key, offset: scrollView.scrollTop - row.start };
      toggled.set(row.id, !(toggled.get(row.id) ?? expanded)); dirty(); requestRender();
      return { handled: true, render: true };
    },
  };
}
