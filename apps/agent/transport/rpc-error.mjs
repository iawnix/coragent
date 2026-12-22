export function rpcErrorFields(error, fallbackCode = "request_failed") {
  return {
    code: error?.code || fallbackCode,
    message: error?.message || String(error),
    retryable: error?.retryable === true,
    ...(typeof error?.action_outcome === "string" ? { action_outcome: error.action_outcome } : {}),
    ...(typeof error?.retry_safe === "boolean" ? { retry_safe: error.retry_safe } : {}),
  };
}

export function fromRpcError(fields) {
  return Object.assign(new Error(), rpcErrorFields(fields));
}
