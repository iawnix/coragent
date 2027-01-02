# Reaction investigation loop

[中文](reaction_investigation.zh-CN.md)

Use this loop to answer a requested reaction/path question, not as a mandatory
sequence for every chemistry calculation. Start from existing evidence and perform
only the missing operations. A Skill handoff changes the operation being performed;
the Agent retains responsibility for interpreting the result and continuing.

## Keep a working scientific decision

In the existing Node plan/notes, retain the current elementary-step hypothesis,
mapped species and electronic state, source materials, alternatives, observed evidence,
and the next calculation with its purpose and bounded settings. For each attempt,
record what changed from the previous attempt and which observation would select the
next action. Use existing Jobs, Artifacts and Results; no new runtime schema or
per-turn checklist is required. Read current assessments before repeating old work.

## Operation handoffs

| Investigation need within the current question | Operation and usable output | Decision after inspection |
| --- | --- | --- |
| What structures were requested? | [material-preparation](../../structure-prep/SKILL.md): original identity, graph/state, explicit-H order, mapped materials and source geometries | Establish graph identities and full atom correspondence before seed generation or optimization; carry them through calculations and reuse suitable existing geometries |
| What elementary step is being tested? | reaction-investigation: proposed bond changes, conformers/sites/states, alternatives and falsifiers | If endpoints span multiple steps, investigate intermediates; a failed input is not a falsifier of the reaction |
| How can the reacting atoms approach? | [reactive-geometry](../SKILL.md): source-preserving poses, contact/protected-bond checks and rejected alternatives | Inspect actual local geometry, then select a constrained refinement or path search; revise the pose if it clashes |
| Where is a saddle candidate? | [candidate-generation](../SKILL.md): QST/TS optimization, scan or NEB outputs, selected frame and constraints | Refine a plausible peak as a saddle; classify a failed calculation and change the diagnosed cause |
| Is it the intended saddle and connection? | [validation](../../validation-energetics/SKILL.md): stationary evidence, mode assignment, both IRC directions and endpoint comparisons | Missing evidence requests a calculation; failed evidence returns a concrete diagnosis to construction/search or revises the hypothesis |
| What mechanism does the evidence support? | reaction-investigation plus [energetics](../../validation-energetics/SKILL.md): connected steps, competing pathways and comparable energies | Identify remaining alternatives and missing steps; one validated TS does not establish an entire mechanism or selectivity |
| Are the requested conclusions deliverable? | [chemical-report](../../chemical-report/SKILL.md): claims tied to primary materials, conditions and limitations | Close only the agreed scope; unfinished calculations remain work, not a successful mechanism report |

Use the [candidate/validation handoff](reaction_task_interface.md)
to keep candidate identity and the requested next operation explicit. Attach actual
evidence, not a list of boxes marked complete. Unknown, contradicted and supported
claims remain distinct.

## Match prerequisites to the operation

A source structure may be suitable for the next exploratory operation without being
a verified minimum or saddle. Label generated, constrained and unconverged geometries
as such and inspect their identity, mapping, local geometry and state. A catastrophic
overlap check alone does not verify the molecular graph or intrafragment geometry.

For association reactions, a frequency-verified minimum of the complete reactant
complex is not a universal prerequisite for TS exploration. Prepare reliable monomers,
assemble mapped poses with intact fragments, and select constrained refinement,
scans, QST, NEB or direct saddle optimization according to the available evidence.
QST needs compatible ordered structures; a particular NEB method may need relaxed
endpoints. Check the selected method's requirements instead of imposing one method's
prerequisites on all alternatives. Preserve constraints in the evidence; final saddle
and connectivity claims still require their own validation.

A forward/reverse IRC endpoint may need further integration or basin optimization.
An incomplete path is not evidence of the wrong product. A complete path to a different
basin, or an unrelated imaginary mode, is information for revising the candidate or
mechanism. Do not keep requesting the same missing evidence from an unsuitable seed.

## Recovery and stopping

After each failed attempt, use [search recovery](../../validation-energetics/references/search_recovery.md):
separate invalid inputs, execution failures, numerical stalls and chemical contradictions.
Preserve the failed branch, select a changed input or method justified by that diagnosis,
and perform the next authorized operation. Reading the same instructions again or
publishing another failure summary is not a substitute for making that change.

If mapped geometries are missing but can be constructed from the supplied species,
construct them. A repeated unsafe interpolation calls for different geometry construction,
not a demand that the user provide the finished endpoint. Use an existing serializer
for fragile solver formats; verify each structure block before submission.

Bound attempts by conformers/poses, optimizer steps and an explicit resource allowance.
Distinguish a chosen attempt limit from a user or installation limit: exhausting one
attempt calls for replanning within the authorized scope, not an invented requirement
for renewed permission. If the total cost cannot reasonably be bounded, establish a
concrete budget with the user. Stop for an actual exhausted limit, unavailable required
resource, unresolved user-dependent ambiguity or user stop; explain the alternatives
considered and the specific missing condition. Respect existing blocked/paused task
controls when resuming; this Skill does not override them.

While Jobs run, work on independent questions. When only their results remain, record
the explicit wait and end the turn so Monitor can resume it. At resume, read the pending
decision, inspect newly collected evidence, and continue from that point.

## Execution cadence and resource proportionality

Treat the loop as a scientific decision graph, not a rigid checklist:

- **Tiered search before DFT (never scan blind at high DFT)**: Do not run long relaxed `Opt=(ModRedundant,CalcFC)` scans directly at hybrid or range-separated DFT to hunt for an unknown TS guess. Prefer fast semi-empirical pre-screening (**xTB** via `path_xtb` NEB, xTB constrained scan/opt, or geometric construction) to generate a high-quality TS seed in seconds, then promote directly to the target DFT level for `Opt=(TS,CalcFC,NoEigenTest) Freq` and IRC verification.
- **Match monomer prep to task scope**: When the requested scope is TS discovery and connectivity verification (rather than full monomer thermochemistry), avoid running upfront DFT `Opt=Tight Freq` on every isolated reactant/product monomer before TS exploration; prepare endpoint poses with xTB or fast standard-convergence geometry prep, reserving DFT for the saddle and connectivity checks.
- **Localize trivial checks**: Batch fast (~1–5 s) mapping, alignment, and identity checks on a local `structure` target when available; keep remote HPC queues for electronic-structure, path-search, and IRC jobs.
- **Parallelize independent work**: Run independent endpoints, conformers, candidates, and forward/reverse IRC directions concurrently.
- **Right-size resources**: Match memory/CPUs to basis size (≤10-heavy-atom split-valence DFT typically fits `4–8 CPUs / 2–4 GB`; over-allocating `8–16 GB` starves cluster concurrency).
- **Proportional numerical rigor & LQA-first IRC**: Use Gaussian standard convergence (`Opt=(TS,CalcFC,NoEigenTest)`, `SCF=XQC`, `Int=UltraFine`) by default; escalate to `Opt=Tight`/`VeryTight`/`SuperFineGrid` only when diagnostics show spurious tiny imaginary modes or numerical noise. Screen uncertain saddle candidates with mode-vector inspection or lightweight ±mode displacement optimizations before committing full IRC budget. Default to `LQA` (`IRC=(...,LQA,CalcFC,MaxPoints=50,StepSize=10,Recalc=10)` — write bare `LQA`, never `Algorithm=LQA`, and never bundle Forward and Reverse with `--Link1--`) to avoid HPC corrector divergence in flat valleys; when a path descends smoothly and stops at `MaxPoints`, relax the final accepted geometry with unconstrained `Opt Freq` and validate via `endpoint_relaxation` rather than blindly integrating 150–300 points or chaining fragile `IRC=Restart` jobs.
- **Pivot away from failed QST2 / clashing midpoints and read failure stages accurately**: If QST2 fails in Gaussian Link 101 (`RedCar/ORedCr failed for GTrans`) or a raw Cartesian midpoint fails geometry safety, do not repeat QST2 or stop at `partial`; generate a clash-free path seed with `path_xtb` NEB, xTB constrained scan, or supplied path images. ASE checks the linear images before IDPP, so a colliding linear path requires new endpoints or safe explicit images. Review the reaction mode and geometry before promoting a candidate to direct `Opt=(TS,CalcFC,NoEigenTest) Freq`. Note that Conda's `ERROR conda.cli.main_run:execute(127)` reports line 127 of Conda's runner, not shell exit code 127; inspect `result.json` (`failure_stage`, `execution_diagnostics`) and `gaussian.out` before concluding that a compute platform environment is broken.
