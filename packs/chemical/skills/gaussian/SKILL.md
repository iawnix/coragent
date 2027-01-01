---
name: gaussian
description: Prepare and execute Gaussian XYZ or explicit input jobs, parse native logs, and preserve route, state, energy, gradient, and frequency evidence.
---

# Gaussian backend

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then read the matching input and validation contract in this Skill. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use this Skill when Gaussian is the chosen backend for optimization, single point, QST/TS, frequency, IRC, relaxed scan, electronic-state tracking, or final log evidence. It handles route construction, staged files, native execution, and parsing; the operation Skill defines the scientific question and acceptance criteria.

For TS inputs, follow [candidate generation](../reaction-mechanism/references/candidate_generation.md). Read back the final coordinates before submission. An unchanged minimum is not an independent guess. `NoEigenTest` skips a curvature test and cannot supply a missing reaction coordinate. On a rejected seed, wrong Hessian index, zero imaginary frequencies, or unrelated mode, follow the [recovery playbook](../reaction-mechanism/references/recovery_playbook.md) before retrying. Inspect mode displacements against the proposed bond changes before IRC.

## Registered adapters

- `chemical.gaussian@1`: XYZ shortcut for `sp`, `opt`, `opt-sp`, `opt-freq`, closed-loop `opt-freq-refine` (automatic imaginary-mode displacement & re-opt), and single-Job `ts-irc-verify` (`Opt=(TS,CalcFC) Freq` → forward/reverse IRC → endpoint `Opt Freq` → unified barriers, with optional `--solvent` SMD).
- `chemical.gaussian-input@1`: complete `.gjf`/`.com` input for QST, TS, frequency, IRC, scans, and Link1 jobs.
- `chemical.electronic-gaussian@1`: bound-state `sp`/`opt` and electronic evidence.
- `chemical.state-tracking@1`: state-character tracking from declared electronic inputs.
- `chemical.gaussian-evidence@1`: normalized raw-log sections used by validation.

The path-specific gradient and NEB adapters live in `reaction-mechanism`; Gaussian saddle and IRC checks live in `validation-energetics`.

For the calculations above, prepare the registered adapter request and submit that request with `job_start`. `chemical.gaussian-input@1` checks its explicit input during preparation and again before Gaussian starts; the XYZ shortcut checks geometry when it runs. A software/environment check only establishes that Gaussian can run; it does not validate a new input. Keep the checked adapter in custom multi-step workflows instead of replacing it with an unchecked `g16 < input.gjf` shell command. General shell tools remain available for staging, analysis, and operations outside these adapters.

## XYZ shortcut

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian --version 1 --input geometry=input.xyz --cpus 12 --job-memory-mb 16384 --output prepared/gaussian.json -- --task opt-sp --method M062X --basis '6-31G**' --charge 0 --multiplicity 1
```

Use `opt` for geometry, `sp` for a fixed geometry, and `opt-sp` for both. The wrapper records energies, convergence, optimized geometry, method/basis, state, raw log, and parser summary.

Read `summary.optimization_completed` with `optimization_completion_reason` for optimization status. The parser accepts Gaussian's explicit negligible-force completion while preserving the original four convergence rows and the stricter `final_convergence_satisfied` flag. After a failed attempt, use `result.json.last_attempt` and `last_geometry.xyz` to inspect the last structure and choose a restart; frequency, mode and IRC checks provide the subsequent evidence.

## Explicit input

For `%oldchk=ts.chk`, verify the producing Job and checkpoint first. If the checkpoint is
Artifact `art_12`, run the preparer from the workspace root with
`--input-artifact art_12 --dependency artifacts/art_12/payload=ts.chk` before the `--` separator.
The first flag records provenance. The second stages the file under the name Gaussian reads.
Use the actual ID and match each external checkpoint or `@include` path exactly. A checkpoint
produced by an earlier Link1 section can be reused within the same Job.

If staging fails, review prior IRC logs and path data before resubmitting. A Cartesian
`CalcFC` run can compute a fresh Hessian. Check its starting geometry, method, state,
direction, termination and endpoint identity independently of later checkpoint failures.

Stage a complete input and relative checkpoint/dependency names inside the Job:

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian-input --version 1 --input input=ts.gjf --collect results/ts.chk --output prepared/ts.json -- --method M062X --basis '6-31G**' --charge 0 --multiplicity 1 --validation none
```

Use `--validation opt|sp|frequency|minimum|saddle|irc` to select checks on the calculated output. `--validation none` leaves those task-specific output checks unselected; it does not disable input validation. Keep the final blank section terminator and complete Link1 metadata. For QST2/QST3, use `chemical.qst-prepare@1` from [reaction-mechanism](../reaction-mechanism/SKILL.md) to serialize mapped structures with a separate title, electronic state, and coordinate block for each structure. Prepare the resulting input with `chemical.gaussian-input@1`, submit the prepared request with `job_start`, then inspect `gaussian.out`, `parsed.json`, checkpoint, geometry, and validation fields.

Preparation checks section structure, QST blocks, declared state and resources, and explicit Cartesian geometry. Correct a rejected input and prepare it again; do not bypass a rejection with a direct shell submission. Passing these checks does not establish a chemically sound TS guess. Reuse optimized fragments, preserve their internal geometry during placement, and inspect reaction-center angles and contacts after edits; see [reactive geometry](../reaction-mechanism/SKILL.md).

Read [L101 input guide](references/l101_input_guide.md), [electronic states](references/electronic_states.md), [relaxed scans](references/relaxed_scans.md), and [Gaussian validation](references/gaussian_validation.md) for route and parser details.

Resource settings belong to the Job: preparer `--cpus 12 --job-memory-mb 16384` requests 12 CPUs and 16 GiB total. Omitted runner threads follow that allocation; Gaussian `%mem` leaves the greater of 256 MiB or 10% for overhead (14745 MiB here). Explicit GJF `%nprocshared`/`%mem` are read at preparation and are never rewritten. Without job overrides they supply requirements; with overrides, conflicting threads or insufficient total memory fail before submission. Re-prepare to change resources. Defaults are not hardware limits.

## Inspect or reparse a log

For exploratory explicit inputs, `chemical.gaussian-raw@1` keeps input, dependency and resource checks. It returns the native exit status and leaves output checks unassessed. Use the checked adapters for workflows that require validated steps. Even with `--validation none`, `chemical.gaussian-input@1` parses the log and checks termination, route and energy.

Prepare and submit each request separately with `job_start`. Collect the first Job before preparing the second. Replace `art_12` with the collected log ID in the bound Task workspace. For an existing log, run only the second command.

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian-raw --version 1 --input input=sp.gjf --output prepared/raw.json -- --method M062X --basis '6-31G**'
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian-parse --version 1 --input log=art_12 --output prepared/analysis.json
```

After `job_collect`, inspect `results/gaussian.out` or `results/<step>/gaussian.out` under `output_dir`. For example, run `grep -nE 'SCF Done|Frequencies --|termination' -- "<output_dir>/results/gaussian.out"`. `job_logs` shows wrapper streams. Check `program_returncode`, `parsing` and `check_status` in `results/result.json` (under `last_attempt` for XYZ steps).

`chemical.gaussian-parse@1` uses the structure backend without invoking Gaussian. It extracts the last section by default. Append `-- --section-index 0` for the first section. Inspect `parsed.json`, including termination and parser conflicts. Use domain validation before making claims. A parser error alone calls for reviewing the log and retrying analysis.

## Scientific interpretation

The shortcut tasks produce `ts_diagnostics` with `scientific_validation: not_assessed`.
One imaginary frequency does not establish stationarity. RMSD differences do not
establish reaction connectivity or mapped endpoint identity; differing energies
do not make identical geometries different products. Use the stationary, mode,
and IRC evidence checks in `validation-energetics` with declared reactant/product
materials, electronic state and atom mapping. Compare E and G separately, and
require compatible temperature and standard state before interpreting barriers.

`--endpoint-policy strict` (default) requires completed forward/reverse IRC paths.
`endpoint_relaxation` explicitly permits relaxation of incomplete path endpoints.
`mode_displacement` explicitly selects ±mode seeds and performs no IRC. An IRC
failure never switches methods automatically; the selected policy is recorded.

Set program memory (`--memory-mb` or GJF `%mem`) and total Job memory explicitly
to choose the overhead budget. Program memory must not exceed the total; the
default reserve applies only when program memory is omitted. The preparation
receipt records `memory_policy` and `overhead_budget_mb`, not a peak RSS guarantee.
