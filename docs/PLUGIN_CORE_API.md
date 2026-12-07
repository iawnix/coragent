# Plugin Core services API

Durable plugin tools use `api.coragent.core` to access the current session's research,
artifacts, Jobs and Task through existing public tools. Skills guide the Agent's
use of those tools; Markdown does not execute hooks. See the
[Chinese guide](PLUGIN_CORE_API.zh-CN.md) and the installable
[example extension](../examples/plugins/tools/extension.mjs).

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

`host.coreApiVersion` and `core.version` are `1`. `core.workspace` exposes immutable
`workspace_id`, `workspace_root` and `session_id`, without workspace creation,
switching or initialization. `core.commands` lists the available public commands:

| Domain | Commands |
| --- | --- |
| Research | `research_read`, `research_search`, `research_create`, `research_update`, `research_result` |
| Artifacts | `artifact_create`, `artifact_register`, `artifact_read` |
| Jobs | `job_start`, `job_status`, `job_logs`, `job_collect`, `job_cancel`, `job_probe`, `job_platforms`, `job_resources`, `job_reconcile` |
| Tasks | `task_begin`, `task_read`, `task_update` |

Arguments use the [public tool contracts](../contracts/commands/public-tools.md).
Types are in `apps/agent/plugins/core-services.d.mts`. Calls return `{content, details}`,
with business data in `details.result`. Retain pagination, omission notices and
query advice in `content`; an omitted view is not a complete read. Errors throw
with `toolEnvelope`: command, call identity, failure class, action outcome and
retry information. The service never retries failures automatically.

Every call requires a stable `{key}` chosen by plugin code: 1–128 letters, digits,
dots, underscores, colons or hyphens, beginning with a letter or digit. Within one
outer invocation, the same key/command/arguments reuse the response or error;
changed arguments fail. Use a new key for a fresh observation. Calls execute
sequentially and return independent copies. Identities derive from plugin ID/digest,
outer operation/call and key. Task/Research receipt and revision checks remain;
Jobs retain their request/prepared-file identity. A key does not replace a Job's
business request ID. A new model tool invocation is a new operation.

Always await calls. The service exists only during a Durable tool's `execute`;
return or failure closes it, drains started calls and rejects queued calls that
have not started. Retained references cannot be used in timers, another tool,
hooks or disposers. Process tools and MCP receive neither this object nor reverse
RPC. Compose Core operations in a Durable tool, or through Agent tools and Skills.

Read-only plugin tools can call only read commands. Tools that write declare
`external_write` and are not automatically replayed. Each call checks canonical
arguments, trusted authorities/effects, current task restrictions and Core/plugin
tool admission, and inherits cancellation. Existing code supplies session identity,
task binding, user provenance, limits, read receipts and completion assessment.
Plugins propose completion through `task_update`, never by writing task state.

Successful evidence/Job results enter the existing task progress observer.
Call keys, commands, identities and success/error envelopes appear in the outer
result's `details.core_calls` (or error details). Calls are not separate Pi ToolTasks
and do not emit a full nested hook lifecycle. They are not a cross-module transaction:
a crash can follow a business commit before the outer receipt is saved. Reconcile
business receipts; this does not promise exactly-once external effects. The API
is a contract for trusted in-process plugins, not an OS sandbox. Business event
subscriptions, arbitrary Brief modification and a new validator-registration
protocol are outside this version.


## Public Python adapters (version 1)

Controller-side plugin scripts can import `research_agent.public` (`API_VERSION = 1`).
They must not import another plugin's private libraries or Core implementation modules.

- `public.plugins.invoke_plugin_command(plugin_id, command, request, workspace=Path(...))`
  resolves only declared commands from the session-pinned selection, or current enabled
  selection outside a session. JSON commands consume stdin and emit stdout; a versioned
  name is the contract identifier. Failures preserve structured payloads in
  `PluginCommandError.payload`; interruption/invalid output requires reconciliation.
- Email declares `email_v1`, accepting `{action, root, ...}`: `check`, `prepare` with
  a generic `message`, `send` with `request_file`, and `status` with `receipt_ref`.
  Chemical owns report manifest/event validation; email owns message validation,
  SMTP and delivery receipts. No implicit source checkout fallback is used.
- `public.record_delivery_evidence(root, receipt, title=..., receipt_ref=..., identity=...)`
  journals a fact idempotently and returns any pending projection error. It never sends.
- `public.execution.settings_from_config`, `resolve_target`, `accept`, and
  `verify(config, package, directory, target, nodes, timeout, workers=4)` expose
  effective execution configuration and explicit per-node acceptance. Acceptance
  uses the package-owned public JSON adapter, separate private candidate configs and
  ordinary Jobs; it removes candidate credentials and leaves the active config intact.

These controller-side APIs use the caller's OS authority; they do not impersonate
an invocation-scoped `api.coragent.core` or grant bypasses to Task admission.
