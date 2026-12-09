import { isDeepStrictEqual } from "node:util";

const isPlainObject = value => Boolean(value && typeof value === "object" && !Array.isArray(value));
const definedKeys = value => Object.keys(value).filter(key => value[key] !== undefined);

function changedDocument(previous, value) {
  if (isDeepStrictEqual(previous, value)) return undefined;
  if (!isPlainObject(previous) || !isPlainObject(value)) return { value, replaced: true };
  const previousKeys = definedKeys(previous), valueKeys = definedKeys(value);
  // The replica merges document fields. A changed key set (including fields
  // cleared via undefined) therefore needs a replacement document so removed
  // fields at the Worker do not linger.
  if (previousKeys.length !== valueKeys.length || previousKeys.some(key => value[key] === undefined)) {
    return { value, replaced: true };
  }
  const changed = {};
  for (const key of valueKeys) {
    if (!isDeepStrictEqual(previous[key], value[key])) changed[key] = value[key];
  }
  return Object.keys(changed).length ? { value: changed, replaced: false } : undefined;
}

function sameEntry(previous, value) {
  if (previous === value) return true;
  // Pi Durable entry records are immutable once committed. Their numeric/string
  // IDs and kinds are therefore a stable identity even when a fresh view array
  // is materialized from SQLite for each watch notification.
  return previous && value && previous.id !== undefined && previous.id === value.id && previous.kind === value.kind;
}

/** A presentation-only stream. A new connection always starts with a full view. */
export function createViewStream() {
  let previous, sequence = 0;
  return {
    next(view, nextSequence = sequence + 1, force = false) {
      if (!previous) {
        previous = view;
        sequence = nextSequence;
        return { sequence, view };
      }
      const before = previous.entries, after = view.entries;
      let entries;
      // Durable views and replicas retain immutable history between live updates.
      if (before !== after) {
        let start = 0, end = 0;
        while (start < Math.min(before.length, after.length) && sameEntry(before[start], after[start])) start++;
        while (end < Math.min(before.length, after.length) - start
          && sameEntry(before[before.length - end - 1], after[after.length - end - 1])) end++;
        if (start !== before.length || start !== after.length) {
          entries = { start, deleteCount: before.length - start - end, items: after.slice(start, after.length - end) };
        }
      }
      const replaced = [];
      const docs = Object.fromEntries(Object.entries(view.docs)
        .map(([key, value]) => {
          const change = changedDocument(previous.docs[key], value);
          if (!change) return [key, undefined];
          if (change.replaced) replaced.push(key);
          return [key, change.value];
        })
        .filter(([, value]) => value !== undefined));
      const removed = Object.keys(previous.docs).filter(key => !Object.hasOwn(view.docs, key));
      const failure = view.failure ?? null;
      if (!force && !entries && !Object.keys(docs).length && !removed.length && isDeepStrictEqual(previous.failure ?? null, failure)
        && isDeepStrictEqual(previous.conversation, view.conversation)) return null;
      previous = view;
      const base = sequence; sequence = nextSequence;
      return { base, sequence, ...(entries ? { entries } : {}), docs, removed,
        ...(replaced.length ? { replaced } : {}), failure, conversation: view.conversation };
    },
  };
}

/** Retain unchanged entry identities so renderers can reuse history across frames. */
export function createViewReplica() {
  let view, sequence = -1;
  return {
    apply(frame) {
      if (!Number.isSafeInteger(frame?.sequence) || frame.sequence < 0) throw new Error("Invalid view sequence");
      if (frame.sequence <= sequence) return null;
      if (frame.view) {
        if (!Array.isArray(frame.view.entries) || !frame.view.docs) throw new Error("Invalid view snapshot");
        view = frame.view;
      } else {
        if (!view || frame.base !== sequence || frame.sequence !== sequence + 1) throw new Error("Session view needs resynchronization");
        let entries = view.entries;
        if (frame.entries) {
          const { start, deleteCount, items } = frame.entries;
          if (!Number.isSafeInteger(start) || start < 0 || start > entries.length
            || !Number.isSafeInteger(deleteCount) || deleteCount < 0 || deleteCount > entries.length - start
            || !Array.isArray(items)) throw new Error("Invalid view entries");
          entries = [...entries.slice(0, start), ...items, ...entries.slice(start + deleteCount)];
        }
        const docs = { ...view.docs, ...frame.docs };
        // Live documents bundle generation, tools and compaction. A token update
        // must not invalidate otherwise unchanged tool cards or status panels.
        for (const [key, value] of Object.entries(frame.docs || {})) {
          if (!isPlainObject(value) || !isPlainObject(view.docs[key])) continue;
          if ((frame.replaced || []).includes(key)) continue;
          docs[key] = { ...view.docs[key], ...Object.fromEntries(Object.entries(value).map(([field, item]) =>
            [field, isDeepStrictEqual(view.docs[key]?.[field], item) ? view.docs[key]?.[field] : item])) };
        }
        for (const key of frame.removed || []) delete docs[key];
        view = { ...view, entries, docs, failure: frame.failure, conversation: frame.conversation };
      }
      sequence = frame.sequence;
      return view;
    },
  };
}
