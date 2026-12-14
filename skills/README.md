# Skill catalog and loading language

[English](README.md) | [简体中文](README.zh-CN.md)

**English `SKILL.md` is the default entrypoint.** Pi discovers names, descriptions,
and paths; the Agent reads bodies and references on demand. `SKILL.zh-CN.md` is
a Chinese translation, not an automatic locale switch or duplicate skill.
The Agent can explicitly read it when needed and respond or write reports in
the user's requested language. See [Skills and the execution catalog](../docs/EXTENSIONS.md)
for implementation and resource maintenance.

Skills guide scientific operations, method/backend adapters, and research
coordination using bundled helpers or task-specific inputs and scripts.
The catalog intentionally distinguishes those roles. A catalog classification
uses categorized executor paths as the canonical interfaces. Convenience entries in
`execution.json` do not set a capability ceiling.

`core/` contains the built-in workflow, memory and execution-platform Skills. Chemistry, email, batch-scheduler guidance and Qrun are optional plugins under `packs/` (each with a canonical `skills/` + `scripts/` layout) and become available after explicit installation. Plugins supply their own Skills, tools and resources; compute environments are attached or prepared separately. Core can run with zero plugins.

### Scientific workflows and evidence (`packs/chemical`)

These Skills describe the scientific workflow stage and evidence gates. They delegate
electronic-structure runs to the backend adapters below.

| Skill | Purpose |
| --- | --- |
| [structure-prep](../packs/chemical/skills/structure-prep/SKILL.md) | Prepare and screen chemical structures: resolve names/SMILES/materials, build 3D inputs, run geometry preflight safety and atom mapping, and inspect structure metrics. |
| [reaction-mechanism](../packs/chemical/skills/reaction-mechanism/SKILL.md) | Investigate chemical reaction mechanisms: construct reactive complexes, generate TS candidates and pathways (scans, NEB, LLM-guided TS), search MECP/surface crossings, and recover stalled searches. |
| [validation-energetics](../packs/chemical/skills/validation-energetics/SKILL.md) | Select computational chemistry backends and levels of theory, validate minima/TS/IRC connectivity and job health, and compute consistent thermochemistry, barriers, and kinetics. |
| [chemical-report](../packs/chemical/skills/chemical-report/SKILL.md) | Write illustrated research reports from evidence, with molecular structures, energy plots, data tables, methods, conclusions, and traceable sources. |

### Method and backend adapters (`packs/chemical`)

These Skills describe a calculation engine or software binding. They supply
recipes, closed-loop operators, and parser limits to the scientific workflows above;
they do not define the research question by themselves.

| Skill | Purpose |
| --- | --- |
| [cf22d](../packs/chemical/skills/cf22d/SKILL.md) | Adapt declared CF22D/PySCF inputs, closed-loop optimization/TS verification, and parser evidence to the registered pyscf binding. |
| [pyscf](../packs/chemical/skills/pyscf/SKILL.md) | Run general PySCF DFT workflows across declared functionals (`chemical.pyscf@1`) and standalone PySCF API conventions. |
| [crest](../packs/chemical/skills/crest/SKILL.md) | Adapt CREST for bounded conformer and rigid-fragment ensemble operations while preserving identity, evidence and provenance. |
| [gaussian](../packs/chemical/skills/gaussian/SKILL.md) | Adapt Gaussian for declared quantum-chemical calculations, closed-loop opt/freq/TS/IRC verification, and parser boundaries. |
| [xtb](../packs/chemical/skills/xtb/SKILL.md) | Adapt declared GFN2-xTB inputs, closed-loop refinement/TS/conformer screening, native bindings, and parser evidence. |

### Coordination and delivery

| Skill | Purpose |
| --- | --- |
| [research-memory](core/research-memory/SKILL.md) | Resume research through persistent problem Nodes, explicit relations, execution observations and immutable Results. |
| [research-workflow](core/research-workflow/SKILL.md) | Coordinate research problems, domain Skills, durable Jobs, materials and evidence-based Results through the native Pi loop. |
| [email](../packs/email/skills/email/SKILL.md) | Provide generic SMTP email delivery with durable idempotent receipts. |

### Compute infrastructure

| Skill | Purpose |
| --- | --- |
| [execution-platforms](core/execution-platforms/SKILL.md) | Named platforms, entries, environments, storage and multi-platform plans. |
| [qrun](../packs/qrun/skills/qrun/SKILL.md) | Operate the bundled local Qrun job queue for single-machine execution and resource limits. |
| [batch-schedulers](../packs/batch-schedulers/skills/batch-schedulers/SKILL.md) | Configure Qrun, TRI, PBS, Torque and Slurm targets, select resources and diagnose native queue/accounting results. |
