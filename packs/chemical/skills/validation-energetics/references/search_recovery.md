# Search diagnosis and recovery

[中文](search_recovery.zh-CN.md)

## Contents

- [Evidence-directed recovery decisions](#evidence-directed-recovery-decisions)
- [Reusing interrupted calculations](#reusing-interrupted-calculations)
- [Local chemical diagnosis](#local-chemical-diagnosis)

Use collected primary evidence to distinguish execution, numerical and chemical
failures. Preserve the original request/log/checkpoint and explain the changed
hypothesis or setting in a new immutable Job. Reconcile running/unknown jobs before
resubmission. Independent hypotheses may run in parallel within the budget; no
fixed failure count, mandatory phase sequence or hardcoded route state machine
is needed. Record observations and next decisions in the existing research Node.

## Evidence-directed recovery decisions

Recovery routing belongs to the Agent's scientific reasoning, backed by
deterministic diagnostic evidence (`chemical.attempt-diagnostics@1` when
applicable declared bond-order changes and geometry/trajectory frames exist,
`chemical.geometry-safety@1`, `chemical.endpoint-balance@1`, and parsed
Gaussian/xTB/scheduler diagnostics) rather than a hardcoded route-transition
table. For pure queue, environment, input-syntax, or no-bond-change torsional
failures, inspect the scheduler, environment, input, or coordinate outputs
directly instead of fabricating `bond_changes` for `attempt-diagnostics`.
Read the earliest substantive diagnostic from the parser or reviewed path result
instead of inferring a cause from a nonzero exit code or trailing crash footer.

Classify each failure into one of four orthogonal recovery actions before
launching the next immutable Job, and record the parent attempt, changed
variable, and falsifying observation in the owning Node:

1. **Input, state, or execution repair** (`input_syntax`, `route_mismatch`,
   `mapping_mismatch`, `electronic_state_mismatch`, `execution_error`,
   `unknown_job`, bare solver signal): fix the binding, mapping, charge/spin, or
   staged input first—never silently degrade to another search method.
2. **Same-route numerical or seed revision**: repeating a method (including
   `direct-ts`, `scan-xtb`, `neb-xtb`, or QST) is valid whenever the diagnosis
   justifies a concrete change—such as a physically distinct seed (verified via
   `seed_audit`), a fresh Hessian (`CalcFC`/`CalcAll`), smaller trust radius,
   Cartesian vs. redundant internals, `SCF=XQC`, or restarting from a reviewed
   intermediate frame.
3. **Topology-matched branch switch**: switch candidate generation based on the
   reaction topology and physical trajectory rather than a fixed fallback order:
   - Code-as-Geometry (`ts_geometry_primitives.py`) + `geometry-safety` when
     interpolation clashes or stereoelectronics/coupled internal coordinates
     matter;
   - `chemical.scan-xtb@1` (sequential seeding by default) when 1–2 dominant
     internal coordinates track the barrier—verify whether the candidate is a
     strict interior peak (`is_interior_peak`) rather than a repulsive boundary
     wall before promoting it to direct TS optimization;
   - `chemical.neb-xtb@2` for multi-coordinate paths between compatible
     endpoints (xTB-optimized compatible endpoints suffice for xTB-level NEB;
     upfront DFT `Opt Freq` is not required for screening);
   - CREST / conformer or complex sampling when steric crowding or spectator
     torsions dominate;
   - `chemical.qst-prepare@1` (QST2/QST3) only when complete explicit mapping
     and compatible endpoints (plus a checked guess for QST3) pass geometry
     preflight.
4. **Mechanistic hypothesis revision**: when repeated physical diagnostics
   (`attempt-diagnostics`) contradict the single-step framing (e.g., persistent
   collapse to one basin, unintended side reactions, high-strain four-center
   failure, or elevated spin contamination), revise the elementary step—split
   into stepwise intermediates, test an explicit solvent/proton shuttle, or
   switch electronic/spin state (including MECP).

Lower-level scan, NEB, and constructed seeds remain unvalidated candidates and
still require target-level stationary, mode, and IRC checks.

| Observation | Inspect first | Evidence-directed response |
| --- | --- | --- |
| Import/executable/license/queue/transport failure | Selected binding, activation, paths, stderr, scheduler and Job state | Repair that execution route; do not infer a chemical failure or silently change method |
| Route/output mismatch | Actual staged input and echoed route, linked sections, checkpoint state, effective method/basis | Correct preparation/parser scope; random coordinate perturbation cannot repair a route mismatch |
| SCF nonconvergence or unstable state | Short contacts, charge/spin, orbital occupation, energy/S² trend and available stability/character diagnostics | Use suitable initial orbitals, damping or solver options, or revise electronic method with reasons; convergence alone is not state continuity |
| Geometry/TS optimizer stalls | Last accepted coordinates, force/displacement trends, trust radius, Hessian age and reaction-center distortion | Consider a fresh Hessian, smaller trust radius, alternate internal/Cartesian coordinates or a justified integration grid; change a diagnosed cause, not every setting at once |
| Extra/small imaginary modes | Actual displacement vectors, optimization thresholds, loose fragments/torsions, grid and rotational/translational contamination | Tighten/recompute when numerical; sample conformers or revise the seed when chemically different; do not delete modes to satisfy a count |
| NEB spikes, bunching or severe bends | Per-image energies/forces, collisions, mapping, endpoints, spectator motion and multiple basins | Revise images/IDPP, image density or conformer/step hypothesis; more steps cannot fix a wrong map |
| IRC stops early | Integration termination, point budget, step size, force trend and final geometry | Continue/recompute with a justified step/Hessian policy; optimize endpoints before calling a finite path disconnected |
| Both IRC directions reach one basin | Confirm sufficient paths, mode displacement and TS identity first | Inspect displacement direction/size and candidate character; repeated complete same-basin evidence should revise the candidate or elementary-step hypothesis |
| Parser rejects a terminated run | Raw method/section, units, atom order, final geometry and unsupported quantities | Preserve raw data and use a verified adapter; normal termination does not make an earlier SCF value the target energy |

## Reusing interrupted calculations

A checkpoint can contain geometry, orbitals and force constants, but its existence
does not prove compatibility or completion. Check its atom order, charge/spin,
method and producing section before staged reuse. Fresh Hessians cost evaluations;
include them in the budget. Do not run unknown duplicate jobs or overwrite history.

Choose a failed-search frame using finite forces, plausible local geometry,
reaction-coordinate progress and electronic consistency. A TS optimizer is a
saddle search: its lowest-energy frame may have fallen into a minimum and is not
a default restart choice. Keep frame identity and the reason for selection.
NEB restart images must come from collected, reviewed paired geometry/energy
records; v2 does not automatically restore FIRE/BFGS state.

## Local chemical diagnosis

Inspect desired and undesired proton transfer, short contacts, fragment collapse,
steric approach, spectator participation, and angle/torsion changes. Use explicit
atom IDs and an appropriate local alignment; global RMSD can hide a moved reaction
center, while a local alignment may expose displaced spectators. The
[local diagnostics](../../structure-prep/references/local_diagnostics.md) report
geometry only. Bond orders, charges, spin density and orbital character require
separate electronic evidence; covalent-radius thresholds are not bond or mechanism
proof. Watch trajectories with the [report tools](../../chemical-report/references/research_tools.md).

When evidence repeatedly challenges a route, revisit concerted/stepwise hypotheses,
proton shuttles, solvent/catalyst participation, orientation/conformers, atom mapping,
spin and competing sites. Use discriminating calculations and revise the plan;
small seed variations are useful only when they test a specific remaining uncertainty.
Final classical TS claims still require stationarity, appropriate mode and endpoint
connectivity; excited/crossing problems need their own criteria.

Before another costly attempt, compare its actual mapped geometry and settings with prior successes and failures. State which unresolved cause the change tests and what outcome will change the next decision. Repeated optimizer failures without new geometric evidence should trigger pose/conformer exploration or a bounded lower-cost scan/path search, not only new Gaussian keywords. Inspect the first substantive solver diagnostic before a final crash/termination footer.

For IRC recovery, follow [staged connectivity checks](ts_connectivity.md): inspect existing endpoints before extending. Limit each branch to three justified attempts. Review parser conflicts against source output before deciding whether recalculation is necessary.
