import { createReadTool, createWriteTool, createEditTool, createBashTool } from "@earendil-works/pi-durable/tools";
import { loadPi } from "./source.mjs";
import { adaptCodingTool } from "./tool-adapter.mjs";

const pythonDiscovery = '"$CORAGENT_PYTHON" -m research_agent.application.executors --list-python';

export async function createCodingTools(cwd, getExecutionSelection = async () => null) {
  const [{ createGrepTool }, { createFindTool }, { createLsTool }, { getToolPath }] = await Promise.all([
    loadPi("grep"), loadPi("find"), loadPi("ls"), loadPi("toolsManager"),
  ]);
  for (const dependency of ["rg", "fd"]) {
    if (!getToolPath(dependency)) throw new Error(`Required coding tool dependency is unavailable: ${dependency}`);
  }
  return [
    ...[createReadTool(), createWriteTool(), createEditTool(), createBashTool()]
      .map(tool => ({ ...tool, executionMode: tool.name === "read" ? "parallel" : "sequential", ...(tool.name === "bash" ? {
        description: tool.description + ` For scientific Python dependencies, discover configured backends with ${pythonDiscovery}. Keep calculations in managed Jobs.`,
        async execute(params, api, context) {
          const selection = await getExecutionSelection(context);
          const prefix = selection
            ? `export CORAGENT_TASK_EXECUTION='${JSON.stringify({ ...selection, workspace_root: cwd }).replaceAll("'", "'\\''")}'\n`
            : "unset CORAGENT_TASK_EXECUTION\n";
          const result = await tool.execute({ ...params, command: prefix + params.command }, api, context);
          if (!result.isError || !/^ModuleNotFoundError: No module named /m.test(result.structuredOutput?.output ?? "")) {
            return result;
          }
          const message = (selection?.unselected ? "For scientific work, bind the target or select a ready plan item first. " : "")
            + `Check the import and interpreter. For scientific dependencies use ${pythonDiscovery}, then add --backend NAME. `
            + "Use local_helper_argv only for permitted local helpers. Prepare scientific scripts with --script and --backend for job_start. Keep the control environment unchanged.";
          return { ...result, diagnostics: [...(result.diagnostics ?? []), { severity: "info", code: "python_binding_hint", message }] };
        },
      } : {}) })),
    ...[createGrepTool(cwd), createFindTool(cwd), createLsTool(cwd)].map(adaptCodingTool),
  ];
}
