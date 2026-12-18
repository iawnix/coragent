/** Compaction writes may wait for the next boundary; queued inputs may not. */
export const hasPendingInput = items => Array.isArray(items) && items.some(item => item?.mode !== "write");
