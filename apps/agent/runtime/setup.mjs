import { closePluginResolver } from '../resources/plugins.mjs';
import { codingExecutionContext } from "../tasks/execution-plan.mjs";
import { loadPi } from "./source.mjs";
import { createContextManager, contextPolicy, contextInputBudget } from "../context/manager.mjs";
import { createCacheDiagnostics, cacheDiagnosticWriter } from "../context/cache-diagnostics.mjs";
import { wrapModelRuntimeWithGate } from "./model-gate.mjs";
import { requestCaptureWriter } from "../context/request-capture.mjs";
import { recordUserSources } from "../tools/user-sources.mjs";
import { createInputAdmission, createInputService, bindUserInputConversation, INPUT_ADMISSION_SERVICE_ID } from "./admission/input.mjs";
import { createJobAdmission, JOB_ADMISSION_SERVICE_ID } from "./admission/jobs.mjs";
import { createSessionAdmission, SESSION_ADMISSION_SERVICE_ID } from "./admission/session.mjs";
import { createTaskController } from "../tasks/controller.mjs";
import { createTaskTools } from "../tasks/tools.mjs";
import { createMonitorService, recordRun, MONITOR_SERVICE_ID } from "../tasks/service.mjs";
import { CLIENT_QUERIES_SERVICE_ID, createClientQueries } from "./services/queries.mjs";
import { basename, dirname, join } from "node:path";
import { readFile } from "node:fs/promises";
import { createHarnessSettings, configureHarnessHttp, ExecutionEnvs, findInitialAgentModel } from "./harness-config.mjs";
import {
  Harness, createRegistry, defineExtension, hook, section,
  GenerationTask, CompactionTask, ToolTask, LiveDoc, InboxDoc,
} from "@earendil-works/pi-durable";
import { createCodingTools } from "./coding-tools.mjs";
import { loadProductSkills } from "../resources/skills.mjs";
import { createCoreTools } from "../tools/registry.mjs";
import { loadPluginRuntime } from "../plugins/runtime.mjs";
import { createCoreServices } from "../plugins/core-services.mjs";
import { bindRuntimeSurface, readRuntimeSurface } from '../plugins/session.mjs';
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { TODO_CONTEXT as PI_TODO_CONTEXT } from "@earendil-works/chord/context";
import { createSystemPromptManifest } from "./prompt.mjs";
import { createPackageSourceReadGuard } from "./policy.mjs";
import { wrapToolForHarness } from "../tools/envelope.mjs";
import { createToolExecutionContext } from "../tools/context.mjs";
import { create_python_runtime_bridge, create_query_runtime_bridge } from "../bridge/client.mjs";
import { RESEARCH_MEMORY_WRITE_PRINCIPAL } from "../bridge/ports.mjs";
import { createTransactionCoordinator } from "../bridge/transactions.mjs";
import { createCoRAgentCredentialStore } from "./credentials.mjs";


const sourceRoot = process.env.CORAGENT_PI_RUNTIME_ROOT;
if (!sourceRoot) throw new Error("CoRAgent worker requires CORAGENT_PI_RUNTIME_ROOT");
const { estimateContextTokens } = await loadPi("estimate", sourceRoot);
// Pinned Pi transaction primitive keeps Monitor admission atomic with native input.
const { admitSubmission } = await loadPi("submissions", sourceRoot);

export async function createCoRAgentHarness(databasePath, options) {
  const producerToken = process.env.CORAGENT_INPUT_PRODUCER_TOKEN;
  delete process.env.CORAGENT_INPUT_PRODUCER_TOKEN;
  if (!producerToken) throw new Error("Worker requires supervised input producer identity");
  const { cwd, workspaceId, id: sessionId } = options.metadata;
  const { ModelRuntime } = await loadPi("modelRuntime", sourceRoot);
  const credentials = await createCoRAgentCredentialStore({ sourceRoot });
  const modelRuntime = await ModelRuntime.create({ credentials });
  const { SettingsManager } = await loadPi("settings", sourceRoot);
  const settingsManager = SettingsManager.create(cwd);
  await configureHarnessHttp(settingsManager);
  const executionEnvs = new ExecutionEnvs(cwd);
  let commandBridge, queryBridge, harness, taskController, cacheLog, pluginRuntime;
  try {
    const resolved = await findInitialAgentModel(
      settingsManager,
      modelRuntime,
      options.model === undefined ? undefined : { provider: options.provider, model: options.model },
    );
    const loadedSkills = await loadProductSkills({ plugins: options.extensions.plugins });
    let coreTools;
    pluginRuntime = await loadPluginRuntime(loadedSkills.plugins, {
      workspaceRoot: cwd,
      storeResult: request => commandBridge.execute_command("artifact_register", request),
      recordedSurface: await readRuntimeSurface(dirname(databasePath), options.extensions.digest),
      dataRoot: process.env.CORAGENT_PLUGIN_DATA_ROOT ?? (process.env.CORAGENT_INSTALL_ROOT ? join(process.env.CORAGENT_INSTALL_ROOT, 'state/plugins') : undefined),
      getTaskBinding: context => taskController.binding(context),
      createCoreServices: invocation => createCoreServices({ ...invocation, tools: coreTools, workspaceId,
        beforeCall: async (call, api, context) => {
          const blocked = await beforeTool(call, api, context);
          if (blocked?.block) throw Object.assign(new Error(blocked.block), { code: 'plugin_core_task_restricted', failure_class: 'authorization' });
          // Nested service calls also obey installed plugin ToolTask admission hooks.
          for (const extension of pluginRuntime.extensions) for (const item of extension.hooks ?? []) {
            if (item.task !== hook(ToolTask, {}).task || !item.handlers.beforeTool) continue;
            const snapshot = Object.freeze({ name: call.name, arguments: structuredClone(call.arguments) });
            const decision = await item.handlers.beforeTool(snapshot, api, context);
            if (decision?.block) throw Object.assign(new Error(decision.block), { code: 'plugin_core_policy_blocked', failure_class: 'authorization' });
          }
        },
        afterCall: (name, response, context) => taskController.observeToolResults([
          { model: [{ role: 'toolResult', toolName: name, details: response.details }] },
        ], context),
      }),
      configRoot: process.env.CORAGENT_PLUGIN_CONFIG_ROOT ?? (process.env.CORAGENT_INSTALL_ROOT
        ? join(process.env.CORAGENT_INSTALL_ROOT, "generated/plugins") : undefined),
    });
    const unavailablePlugins = new Set(pluginRuntime.diagnostics.filter(item => item.state === "unavailable" && !item.server).map(item => item.id));
    if (unavailablePlugins.size) {
      loadedSkills.skills = loadedSkills.skills.filter(skill => !skill.plugin_id || !unavailablePlugins.has(skill.plugin_id));
      const unavailableFiles = new Set(
        loadedSkills.plugins.filter(plugin => unavailablePlugins.has(plugin.id)).flatMap(plugin => plugin.resourceFiles ?? []),
      );
      if (unavailableFiles.size) {
        loadedSkills.resourceFiles = loadedSkills.resourceFiles.filter(file => !unavailableFiles.has(file));
      }
    }
    const combinedDiagnostics = [...loadedSkills.diagnostics, ...pluginRuntime.diagnostics];
    await bindRuntimeSurface(dirname(databasePath), options.extensions.digest, {
      ...pluginRuntime, skills: loadedSkills.skills.filter(skill => skill.plugin_id),
      diagnostics: combinedDiagnostics,
    });
    const pluginDiagnostics = Object.freeze({
      schema_version: "coragent-session-plugin-diagnostics/1",
      binding_digest: options.extensions.digest,
      plugins: loadedSkills.plugins
        .filter(plugin => !unavailablePlugins.has(plugin.id))
        .map(plugin => ({ id: plugin.id, name: plugin.name, version: plugin.version, digest: plugin.digest })),
      tools: pluginRuntime.tools.map(tool => ({ name: tool.name, effect: tool.metadata?.effect ?? null })),
      skills: loadedSkills.skills.filter(skill => skill.plugin_id).map(skill => ({ name: skill.name, plugin_id: skill.plugin_id })),
      get diagnostics() { return [...loadedSkills.diagnostics, ...pluginRuntime.diagnostics].map(item => ({
        ...(item.server ? { server: item.server } : {}),
        id: item.id,
        state: item.state ?? "unavailable",
        error: typeof item.error === "string" ? item.error : "Unavailable",
      })); },
    });
    commandBridge = create_python_runtime_bridge({ workspace_root: cwd, workspace_id: workspaceId });
    queryBridge = create_query_runtime_bridge({ workspace_root: cwd, workspace_id: workspaceId });
    const transactionCoordinator = createTransactionCoordinator({ bridge: commandBridge, workspaceRoot: cwd });
    const businessTools = createCoreTools({ commandBridge,
      getTaskBinding: context => taskController.binding(context),
      getWaitedJobIds: async context => {
        const task = await taskController.current(context, { includeExecution: false });
        return task?.state === "waiting" ? (task.wait?.job_ids || []) : [];
      },
      getResearchTaskId: async context => (await taskController.current(context, { includeExecution: false }))?.user_task_id ?? null,
      bindResearchNode: (nodeId, context, taskId) => taskController.bindResearchNode(nodeId, context, taskId) });
    const promptManifest = createSystemPromptManifest({
      native: { source: join(loadedSkills.packageRoot, "apps/agent/prompts/coragent.md"), text: `Working directory: ${cwd}\n\n${await readFile(join(loadedSkills.packageRoot, "apps/agent/prompts/coragent.md"), "utf8")}` },
      skills: { source: loadedSkills.skillsRoot, items: loadedSkills.skills },

    });
    const harnessSettings = contextPolicy(createHarnessSettings(settingsManager));
    const captureRequest = process.env.CORAGENT_REQUEST_CAPTURE === "1"
      ? requestCaptureWriter(join(dirname(databasePath), "request-bodies"), { sessionId, workspaceId }) : undefined;
    cacheLog = process.env.CORAGENT_CACHE_DIAGNOSTICS === "1" || captureRequest
      ? cacheDiagnosticWriter(join(dirname(databasePath), "request-cache.jsonl")) : null;
    const cacheDiagnostics = cacheLog ? createCacheDiagnostics({ write: record => cacheLog.write(record), captureRequest }) : null;
    const contextManager = createContextManager({ bridge: commandBridge, coordinator: transactionCoordinator,
      sessionId, estimateContextTokens, getCompactionPolicy: () => harnessSettings.compaction,
    });
    const pluginResourceRoots = [...new Set(
      loadedSkills.plugins
        .filter(plugin => !unavailablePlugins.has(plugin.id) && typeof plugin.root === "string")
        .map(plugin => basename(dirname(dirname(plugin.root))) === ".versions" ? dirname(dirname(plugin.root)) : plugin.root),
    )];
    const packageReadGuard = createPackageSourceReadGuard({ packageRoot: loadedSkills.packageRoot, cwd,
      publicKnowledgeRoots: loadedSkills.skills.map(skill => dirname(skill.filePath)),
      publicResourceFiles: loadedSkills.resourceFiles,
      pluginRoots: pluginResourceRoots,
    });
    const toolContext = createToolExecutionContext({
      workspace_root: cwd, workspace_id: workspaceId, session_id: sessionId, operation_id: null,
      replay_mode: "normal", principal: RESEARCH_MEMORY_WRITE_PRINCIPAL,
      allowed_authorities: ["host_read", "kernel_read", "kernel_write", "runtime_read", "execution_runtime", "research_write", "artifact_runtime", "external_side_effect", "task_control"],
      allowed_effects: ["read", "research_write", "result_collection", "artifact_write", "execution_control", "external_write", "task_write"],
    });
    const taskTools = createTaskTools(() => taskController);
    coreTools = [...businessTools, ...taskTools];
    const durableTools = [...businessTools, ...pluginRuntime.tools, ...taskTools].map((tool) => wrapToolForHarness(tool, {
      toolContext,
      invocation: api => ({ workspaceRoot: cwd, sessionId,
        operationId: String(api.taskId) }),
    }));
    let jobAdmission, inputAdmission;
    async function beforeTool(call, api, context) {
      const tool = durableTools.find(tool => tool.name === call.name);
      const effect = ["read", "grep", "find", "ls"].includes(call.name) ? "read" : tool?.metadata?.effect;
      const restriction = await taskController.toolRestriction(context, call.name, { effect });
      if (restriction) return { block: restriction };
      const packagePolicy = packageReadGuard({ toolName: call.name, args: call.arguments });
      if (packagePolicy?.block) return { block: packagePolicy.block.reason || String(packagePolicy.block) };
      return undefined;
    }
    const recordedUserSources = new Set();
    async function readControlState(api, context, { includeTask = true } = {}) {
      const live = await api.snapshot(LiveDoc, api.conversationId, context);
      const inputIds = live?.run?.inputs || [];
      const actualUserIds = [], sources = [], inputs = [];
      for (const id of inputIds) {
        const record = await (await harness.submission(id, context)).status(context);
        const origin = await inputAdmission.origin(record, context);
        if (origin?.producer === "user") actualUserIds.push(String(id));
        sources.push({ producer: origin?.producer ?? "unknown", reason: origin?.reason ?? "unknown" });
        inputs.push({ record, origin });
      }
      if (!includeTask) return { sources, inputs, state: null };
      return { sources, inputs, state: {
        task: await taskController.current(context, { includeExecution: false }), input_ids: inputIds,
        actual_user_submission_ids: actualUserIds,
        automatic_continuation_enabled: taskController.health().automatic_continuation_enabled,
      } };
    }
    const registry = createRegistry();
    registry.install(defineExtension({ name: "coding-tools", tools:
      await createCodingTools(cwd, async context => {
        const task = await taskController.current(context, { includeExecution: false });
        return codingExecutionContext(task);
      }),
    }));
    registry.install(defineExtension({ name: "coragent-tools", tools: durableTools }));
    registry.install(defineExtension({ name: "plugin-diagnostics", sections: [section("plugin_availability",
      () => {
        const degraded = pluginDiagnostics.diagnostics.filter(item => item.state !== "not_connected");
        if (!degraded.length) return "";
        return `Plugin availability: ${degraded.map(item => `${item.id}${item.server ? "/" + item.server : ""}: ${item.state}`).join(", ")}. `
          + "A service being offline does not disable other capabilities in its plugin. Use session plugin diagnostics for current status.";
      }, { tag: false })] }));
    registry.install(defineExtension({
      name: "coragent-prompt",
      sections: [section("research_agent_system_prompt", () => promptManifest.effective, { tag: false })],
      hooks: [
        hook(GenerationTask, {
          prepareContext: async (view, api, context) => {
            await taskController.ensureRuntime(context);
            cacheDiagnostics?.context(api.taskId, view.head?.id);
            const live = await api.snapshot(LiveDoc, api.conversationId, context);
            const task = await taskController.current(context);
            const sources = await recordUserSources({ harness, admission: inputAdmission, jobAdmission, taskController, api, context,
              inputIds: live?.run?.inputs, bridge: commandBridge, sessionId, recordedIds: recordedUserSources });
            const inputIds = live?.run?.inputs || [];
            const prepared = await contextManager.prepare(view, api, context, { task, input_ids: inputIds,
              event_ids: sources.event_ids });
            // Context persistence is a Monitor pointer. A durable pointer write
            // must never turn an otherwise usable model context into a failed
            // generation; the canonical brief remains readable from research.
            if (prepared?.data) {
              try { await taskController.recordResearchContext(prepared.data, context, task?.user_task_id ?? null); }
              catch { /* Monitor can report the last durable pointer; context stays usable. */ }
            }
            return prepared;
          },
          afterTools: async (_assistant, results, api, context) => {
            await taskController.ensureRuntime(context);
            await taskController.observeToolResults(await Promise.all(results.map(id => api.entry(id, context))), context);
          },
          beforeRequest: (request, api, context) => {
            return (async () => {
              await taskController.ensureRuntime(context);
              const live = await api.snapshot(LiveDoc, api.conversationId, context);
              await recordUserSources({ harness, admission: inputAdmission, jobAdmission, taskController, api, context, inputIds: live?.run?.inputs,
                bridge: commandBridge, sessionId, recordedIds: recordedUserSources });
              const { state } = await readControlState(api, context);
              const stale = contextManager.checkControl(request, state);
              if (stale) return stale;
              await recordRun({ conversation, api, inputIds: state.input_ids, userTaskId: state.task?.user_task_id ?? null, context });
              const admitted = await contextManager.admit(request, String(api.taskId));
              // The durable snapshot is fixed. Recheck live permission and state
              // after telemetry IO; a change prepares a new committed snapshot.
              const current = await readControlState(api, context, { includeTask: false });
              for (const { record, origin } of current.inputs) {
                if (origin.producer !== "user") await taskController.assertExecutionAllowed(record, origin, context);
              }
              const final = await readControlState(api, context);
              const changed = contextManager.checkControl(request, final.state);
              if (changed) return changed;
              if (admitted.messages) cacheDiagnostics?.tag(admitted.messages, { generation_id: String(api.taskId), sources: final.sources });
              return admitted;
            })();
          },
        }),
        hook(GenerationTask, {
          prepareContext: async (view, api, context) => contextManager.prepareControl(view, api, context,
            (await readControlState(api, context)).state),
        }),
        hook(CompactionTask, { prepareSummary: input => contextManager.prepareSummary(input) }),
        hook(CompactionTask, { prepareSummary: input => contextManager.prepareControlSummary(input) }),
        hook(ToolTask, { beforeTool }),
      ],
    }));
    // Install plugin extensions after host admission hooks so plugins can never preempt Core policy.
    for (const extension of pluginRuntime.extensions) registry.install(defineExtension(extension));
    const gatedModels = options.modelGate ? wrapModelRuntimeWithGate(modelRuntime, options.modelGate) : modelRuntime;
    harness = await Harness.open(await openNodeSqliteStorage(databasePath), {
      models: cacheDiagnostics ? cacheDiagnostics.wrap(gatedModels) : gatedModels,
      registry,
      settings: harnessSettings,
      env: executionEnvs.env,
      onReport: (error) => { if (process.env.CORAGENT_DEBUG === "1") console.error(error); },
    }, PI_TODO_CONTEXT);
    const created = (await harness.conversation("root", PI_TODO_CONTEXT)) === undefined;
    const conversation = await harness.root(PI_TODO_CONTEXT, { agent: { cwd, ...(created && resolved.model ? { model: resolved.model } : {}), ...(created && resolved.thinkingLevel ? { thinkingLevel: resolved.thinkingLevel } : {}) } });
    inputAdmission = createInputAdmission({ harness, conversation, LiveDoc, InboxDoc, admitSubmission });
    taskController = createTaskController({ harness, conversation, admission: inputAdmission, LiveDoc, InboxDoc,
      kernel: commandBridge, queryKernel: queryBridge, workspaceId, sessionId, context: PI_TODO_CONTEXT,
      enabled: process.env.CORAGENT_AUTOMATIC_CONTINUATION !== "0" });
    await inputAdmission.checkRecovery(PI_TODO_CONTEXT);
    jobAdmission = createJobAdmission({ admission: inputAdmission, queryKernel: queryBridge, sessionId,
      producerToken, taskController });
    const sessionAdmission = createSessionAdmission({ harness, conversation, LiveDoc, taskController });
    taskController.start();
    const { validateConsumption: _validate, ...jobEventService } = jobAdmission;
    return {
      harness, conversation: bindUserInputConversation(conversation, inputAdmission, harness, sessionAdmission), modelRuntime, settingsManager,
      services: {
        [JOB_ADMISSION_SERVICE_ID]: jobEventService,
        [INPUT_ADMISSION_SERVICE_ID]: createInputService(inputAdmission),
        [SESSION_ADMISSION_SERVICE_ID]: sessionAdmission,
        [MONITOR_SERVICE_ID]: createMonitorService({ controller: taskController, harness, conversation, queryKernel: queryBridge, workspaceId, sessionId, LiveDoc }),
        [CLIENT_QUERIES_SERVICE_ID]: createClientQueries({ workspaceId, sessionId, queryBridge, promptManifest, pluginDiagnostics,
          currentTask: context => taskController.current(context),
          readTelemetry: async (context) => {
            const { estimateContext } = await loadPi("compaction", sourceRoot);
            const [view, agent] = await Promise.all([conversation.context(context), conversation.agent(context)]);
            const model = agent.model && modelRuntime.getModel(agent.model.provider, agent.model.modelId);
            // Reuse Pi's compaction-aware request estimate. It is not an exact tokenizer count.
            const contextWindow = model?.contextWindow || null;
            const inputBudgetTokens = contextWindow === null ? null : contextInputBudget(contextWindow, harnessSettings.compaction,
              harnessSettings.stream?.maxTokens ?? model.maxTokens);
            return { model: agent.model || null, contextWindow,
              contextTokens: estimateContext(view, []), inputBudgetTokens,
              reserveTokens: harnessSettings.compaction.reserveTokens ?? null,
              estimated: true,
              entryId: view.entries.at(-1)?.id ?? null, firstEntryId: view.entries[0]?.id ?? null, headId: view.head?.id ?? null };
          },
        }),
      },
      cleanup: async (context) => {
        try { await taskController.close(); }
        finally {
          try { await executionEnvs.cleanup(context); }
          finally {
            const results = await Promise.allSettled([commandBridge.close(), queryBridge.close(), cacheLog?.flush(), pluginRuntime.cleanup()]);
            await closePluginResolver();
            const errors = results.filter(r => r.status === "rejected").map(r => r.reason);
            if (errors.length === 1) throw errors[0];
            if (errors.length > 1) throw new AggregateError(errors, "Runtime cleanup failed");
          }
        }
      },
    };
  } catch (error) {
    await taskController?.close().catch(() => {});
    await commandBridge?.close().catch(() => {});
    await queryBridge?.close().catch(() => {});
    await harness?.close(PI_TODO_CONTEXT).catch(() => {});
    await pluginRuntime?.cleanup().catch(() => {});
    await closePluginResolver().catch(() => {});
    await executionEnvs.cleanup(PI_TODO_CONTEXT).catch(() => {});
    await cacheLog?.flush().catch(() => {});
    throw error;
  }
}
