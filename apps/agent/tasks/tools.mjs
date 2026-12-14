import { TOOL_CONTRACTS, toolResult } from "../tools/shared.mjs";
import { formatTaskMutationResult, readTask } from "./read.mjs";

export function createTaskTools(getController) {
  return [["task_begin", "begin"], ["task_read", "current"], ["task_update", "update"]].map(([key, method]) => ({
    ...TOOL_CONTRACTS[key],
    async execute(params, api, context) {
      context.abortSignal?.throwIfAborted();
      const controller = getController();
      const result = method === "current" ? await controller.current(context)
        : await controller[method](params, `tool:${api.taskId}`, context);
      if (method === "update") {
        const bounded = result && params?.action === "apply_user_control"
          ? { ...result, task: readTask(result.task, {}) }
          : readTask(result, {});
        return toolResult(bounded, formatTaskMutationResult(bounded, params?.action));
      }
      return toolResult(readTask(result, method === "current" ? params : {}));
    },
  }));
}
