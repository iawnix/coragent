# Installable plugins

[English](EXTENSIONS.md) | [简体中文](EXTENSIONS.zh-CN.md)

Core starts with zero plugins. Sessions, model access, task permissions, Jobs,
research records and artifacts belong to Core. Domain Skills, external tools, scientific
executors, validators, scheduler adapters and environment recipes belong to
optional plugins. Installing a plugin never installs its compute environments.

## Install, activate and remove

```sh
./install.sh plugin install chemical --install-root /absolute/coragent
./install.sh plugin install /absolute/my-skill --install-root /absolute/coragent
./install.sh plugin install /absolute/plugin.tar.gz --install-root /absolute/coragent
./install.sh plugin list --install-root /absolute/coragent
./install.sh plugin disable chemical --install-root /absolute/coragent
./install.sh plugin enable chemical --install-root /absolute/coragent
./install.sh plugin remove chemical --install-root /absolute/coragent
```

An ordinary directory with `SKILL.md` is sufficient for a guidance-only plugin;
the installer generates its manifest and resource inventory in a temporary copy.
Its frontmatter `name` becomes the plugin ID. Source files are not modified.
Official source plugins live in `packs/`; installed selections live in
`plugins/<id>.json` and point to verified `plugins/.versions/<id>/<digest>/`.
Short names such as `chemical` resolve from a source checkout. For an installed
Core release, supply the independent plugin directory or archive explicitly.
Updating or removing a selection retains revision files used by running workers
and prepared Jobs. New workers discover the active selection. No legacy manifest,
CLI or top-level domain configuration aliases are supported.

`CORAGENT_PLUGIN_DIRS` explicitly supplies development roots when no installation
root is selected. Core never falls back to bundled source plugins. Corrupt optional
plugins are reported as unavailable; healthy plugins and Core continue loading.

## Manifest and namespaces

```json
{
  "schema_version": "coragent-plugin/1",
  "requires_core_api": 1,
  "id": "example",
  "name": "Example plugin",
  "version": "1.0.0",
  "skills": ["guide"],
  "execution": [],
  "environments": [],
  "resources": "resources.json",
  "tools": [{
    "name": "inspect",
    "description": "Inspect the current workspace.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": false},
    "command": ["python3", "{plugin}/scripts/inspect.py"],
    "effect": "read",
    "timeout_seconds": 60,
    "pass_environment": []
  }]
}
```

`resources.json` uses `coragent-resources/1` with a `files` mapping from normalized
relative paths to `sha256:<hex>`. It includes `plugin.json` and every resource except
the inventory itself. Symlinks, path traversal, missing or changed files are rejected.
Plugin IDs use lowercase letters, digits and hyphens, starting with a letter,
with at most 32 characters. Skills are named `<plugin-id>/<skill-name>`; tools
are named `p_<plugin-id with hyphens replaced by underscores>__<tool-name>`.
Execution IDs must start with `<plugin-id>.`; environment selections use
`PLATFORM/ENTRY:<plugin-id>.<profile>`.

`config_sections` maps plugin-local section names to a verified Python `validator`,
`validator_function`, optional `generated_filename`, optional `env_var` and
`inject_backends`. Validators run in a bounded isolated Python process and must
use the standard library. Operator data belongs to `[plugins.<id>.<section>]`;
private projections belong exclusively to `generated/plugins/<id>/<filename>`.
Two plugins may both use a section named `settings` or a file named `job.toml`.
Neither can replace the core Job configuration. Credentials use ordinary
`credential:NAME` references and are resolved only in private projections.

## Process tool protocol

The tool reads one JSON request from stdin and writes one JSON response to stdout.
Requests use `coragent-plugin-tool-request/1`, with `tool`, `arguments`, `plugin`
(`id`, `version`, `digest`) and trusted `context` (`workspace_root`, `session_id`,
`operation_id`, `task`, and `config_dir` when installed). These context fields come
from the Harness, never model arguments.

Responses use `coragent-plugin-tool-response/1`, with `ok: true` and `result`, or
`ok: false` and `error`. Keep diagnostics off stdout. The process has a bounded
response size and timeout; cancellation terminates its process group. Environment
forwarding is explicit through `pass_environment`. Tools use Core permission and
task gates; external writes are not automatically replayed. Failed or malformed
responses after a write may mean an unknown outcome and require reconciliation.
Plugins execute as the service account; resource verification is an integrity
check, not an operating-system sandbox.

Official `email`, `batch-schedulers`, `qrun` and `chemical` plugins provide the
optional integrations. SMTP settings belong to `[plugins.email.smtp]`; resolver
settings belong to `[plugins.chemical.name_resolver]`. Every scheduler binding
supplies its own `handler` argv. Adapter-specific resource rules belong to the
adapter. Prepare environments separately with `install.sh compute prepare`.

## System prompt

`apps/agent/runtime/setup.mjs` assembles the working directory, `apps/agent/prompts/coragent.md`,
and discovered Skill descriptions into the system prompt. `apps/agent/prompts/coragent.zh-CN.md`
is a translation for maintenance; it is not injected alongside English or selected by
conversation language. `/sys-prompt` inspects the current worker's actual prompt and sources.

The prompt contains decisions shared across tasks: instruction priority, research
objects, execution ownership, authorization and budgets, evidence, corrections,
and communication. Scientific procedures and full tool examples remain in on-demand
Skills. It instructs the Agent to read applicable workspace AGENTS.md files; the
assembly step does not automatically concatenate them. Research Context reads a bounded
brief at each generation boundary and appends it only when scope or relevant facts
change. `beforeRequest` supplies current task controls and checks the input budget.
The historical brief is neither a new instruction nor authorization; see
[Architecture](ARCHITECTURE.md#context-and-next_run).

Resource checks verify loaded bytes and deterministic tests verify injection and
record behavior. They do not establish model compliance with every rule or replace
actual spending limits and execution permissions.

## Guidance ownership

| Layer | Content |
| --- | --- |
| Resident prompt | Basic Task, Node, Job, Artifact and Result semantics and cross-task principles |
| Tool descriptions and schemas | One operation, parameters, direct effects and critical preconditions |
| research-memory | Problem organization, observations, evidence references, publication and correction |
| research-workflow | Assignment scope, execution coordination, waits, user control, recovery and acceptance |
| Scheduler and domain Skills | Platform integration/diagnosis, scientific methods, software and scientific checks |

Tools are registered by the runtime independently of Skill reads. Model tools and backend commands share snake_case identities such as `research_read` and `job_start`; internal commands are not automatically exposed to the model. Terminal commands such as `/research read` are separate user interfaces. See the [model tool index](../contracts/commands/public-tools.md).

Command catalogs use `coragent-command-catalog/2`; update callers and generated catalogs together. Dotted command names are rejected without aliases. Existing transaction operation labels and request IDs are immutable storage identities, not dispatch routes; preserving them retains receipt digests and idempotent recovery.

## What execution.json does

Each installed Plugin declares its execution catalogs in `plugin.json`
(for example `packs/chemical/execution.json`). Python independently discovers
and validates installed packs and their catalogs in
`backend/src/research_agent/application/execution_catalog.py`. It declares:

- `executors`: convenience entry IDs/versions, scripts, argument templates, input roles, outputs, requirements, and resource digests.
- `validators`: scoped evidence-checking scripts and their input contracts.
- `acceptance_profiles`: checklists for specific deliverables, with scope defined by each profile.

It does not load Skills, orchestrate workflows, or limit the Agent to these scripts.
Selecting `--executor` or `validator_id` requires a registered ID/version as the
contract for that helper. For other methods, submit explicit command, inputs,
outputs, and platform through `job_start`, or prepare a task with
`--script <file.py> --backend <binding>`. Neither requires a new catalog entry.
Bindings in `config.toml` under `execution.platforms.<platform>.schedulers.<entry>.bindings` configure
actual programs, Python, activation scripts and resources. The runtime consumes
the generated component configuration through `CORAGENT_JOB_CONFIG`.

See [Scientific operations](SCIENTIFIC_CAPABILITIES_OPERATIONS.md) for preparation,
submission, collection, and recovery.

## Maintenance

`packaging/coragent_packaging/manifests/resources.json` records bundled Skill, reference, script, and prompt
digests; the execution catalog also pins its script dependencies. After editing resources:

```bash
python3 tools/update_resources.py
python3 tools/update_resources.py --check
python3 tools/lint_skills.py
```

Add Skills under declared roots with matching English and Chinese entrypoints
and references. Update the execution catalog when adding a reusable convenience
executor. Core tool assembly belongs to `apps/agent/`.
