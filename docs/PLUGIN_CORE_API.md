# Plugin Core API (v1)

CoRAgent separates **compute-node execution**, **process adapters**, **controller-side Python scripts**, and **in-session JS Durable tools**. Choose the narrowest surface that fits your plugin; do not import Core internal modules or another plugin's private libraries.

## Extension Surface Decision Matrix

| Plugin component | Runs where | Core API to use | Contract |
| --- | --- | --- | --- |
| Method Skill + Compute-Node Executor (`SKILL.md`, `execution.json`, payload scripts) | Isolated compute env / HPC node | **None** (must remain Core-independent) | Files + CLI args; collected via `job_collect` |
| Process Tool / Scheduler Adapter / Resource Provider (`tools`, `adapters`, `providers`) | Short-lived host subprocess | **None** (no reverse RPC) | Versioned JSON on stdin/stdout |
| Controller-side Python Command / Verification Script (`commands`) | Host controller Python process | **`research_agent.public`** (`API_VERSION = 1`) | Explicit `__all__` exports below |
| In-session Composite Tool (JS Durable extension) | Inside Node Host session | **`api.coragent.core`** (`coreApiVersion = 1`) | Scoped public tool dispatch (`call`) |

See also the [Chinese guide](PLUGIN_CORE_API.zh-CN.md) and the installable [example extension](../examples/plugins/tools/extension.mjs).

---

## 1. In-Session Core Services API (`api.coragent.core`, JS v1)

Durable plugin tools use `api.coragent.core` to compose existing public Agent tools within the active session's permissions, task binding, and audit trail. Skills guide the Agent's use of public tools; Markdown does not execute hooks.

```js
export default host => ({
  tools: [{
    name: 'inspect_research', description: 'Read current research and task',
    parameters: {type: 'object', properties: {}, additionalProperties: false},
    metadata: {effect: 'read'},
    async execute(_args, api) {
      const core = api.coragent.core;
      const research = await core.call('research_read', {}, {key: 'research'});
      const task = await core.call('task_read', {}, {key: 'task'});
      return {content: [...research.content, ...task.content],
        details: {result: {workspace: core.workspace, task: task.details.result}}};
    },
  }],
});
```

`host.coreApiVersion` and `core.version` are `1`. `core.workspace` exposes immutable `workspace_id`, `workspace_root` and `session_id`, without workspace creation, switching or initialization. `core.commands` lists the available public commands:

| Domain | Commands |
| --- | --- |
| Research | `research_read`, `research_search`, `research_create`, `research_update`, `research_result` |
| Artifacts | `artifact_create`, `artifact_register`, `artifact_read` |
| Jobs | `job_start`, `job_status`, `job_logs`, `job_collect`, `job_cancel`, `job_probe`, `job_platforms`, `job_resources`, `job_reconcile` |
| Tasks | `task_begin`, `task_read`, `task_update` |

Arguments use the [public tool contracts](../contracts/commands/public-tools.md). Types are in `apps/agent/plugins/core-services.d.mts`. Calls return `{content, details}`, with business data in `details.result`. Retain pagination, omission notices and query advice in `content`; an omitted view is not a complete read. Errors throw with `toolEnvelope`: command, call identity, failure class, action outcome and retry information. The service never retries failures automatically.

### Call Identity, Lifecycle, and Policy

- Every call requires a stable `{key}` chosen by plugin code: 1–128 letters, digits, dots, underscores, colons or hyphens, beginning with a letter or digit. Within one outer invocation, the same key/command/arguments reuse the response or error; changed arguments fail. Use a new key for a fresh observation.
- Calls execute sequentially and return independent copies. Identities derive from plugin ID/digest, outer operation/call and key. Task/Research receipt and revision checks remain; Jobs retain their request/prepared-file identity. A key does not replace a Job's business request ID.
- Always `await` calls. The service exists only during a Durable tool's `execute`; return or failure closes it, drains started calls and rejects queued calls that have not started. Retained references cannot be used in timers, another tool, hooks or disposers.
- Process tools and MCP receive neither this object nor reverse RPC. Compose Core operations in a Durable tool, or through Agent tools and Skills.
- Read-only plugin tools (`effect: 'read'`) can call only read commands. Tools that write declare `effect: 'external_write'` and are not automatically replayed. Each call checks canonical arguments, trusted authorities/effects, current task restrictions and Core/plugin tool admission, and inherits cancellation. Plugins propose completion through `task_update`, never by writing task state.
- Call keys, commands, identities and success/error envelopes appear in `details.core_calls` (or error details). Calls are not separate Pi ToolTasks and are not a cross-module atomic transaction; reconcile business receipts after crashes. The API is a contract for trusted in-process plugins, not an OS sandbox.

---

## 2. Controller-Side Python Adapter API (`research_agent.public`, v1)

Host-side Python plugin scripts may import **only** the explicitly exported (`__all__`) symbols under `research_agent.public` (`API_VERSION = 1`). Compute-node executors and scheduler adapters must never import `research_agent`.

| Module | Finalized `__all__` exports | Purpose |
| --- | --- | --- |
| `research_agent.public` | `API_VERSION`, `record_delivery_evidence` | Idempotently journal an external delivery fact (`title="External delivery"` by default) and return any pending projection error; never triggers external side effects. |
| `research_agent.public.plugins` | `PluginCommandError`, `resolve_command`, `invoke_plugin_command` | Resolve and invoke a session-pinned plugin JSON command (`stdin` -> `stdout`, e.g. `service_v1`) once with secret scrubbing and bounded output; never auto-retries side effects. |
| `research_agent.public.execution` | `settings_from_config`, `resolve_target`, `accept`, `verify_nodes` | Load effective execution config, resolve targets, invoke the package-owned acceptance adapter, and verify explicitly named compute nodes (`node_env_var`, `schema_version`, optional `expected_executor`) using ephemeral private candidate configs that remove credentials after running. |

### Stability and Boundary Policy (v1)

- `research_agent.public` and `api.coragent.core` are frozen at **v1** and strictly domain/plugin-agnostic: Core never hardcodes plugin-specific schemas, executor names, or service protocols.
- Every module under `backend/src/research_agent/public/` must declare an explicit `__all__`; `tools/lint_architecture.py` enforces both `__all__` boundaries and zero plugin-specific leakage.
- Controller-side Python APIs run with the caller's OS authority; they do not impersonate an invocation-scoped `api.coragent.core` or bypass Task admission.
- Event subscriptions, arbitrary Brief mutation, reverse RPC from subprocesses, and new validator-registration protocols are out of scope for v1.
