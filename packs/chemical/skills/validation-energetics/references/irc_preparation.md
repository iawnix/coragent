# IRC input preparation

IRC input preparation belongs to transition-state validation: it prepares forward and reverse inputs from a validated saddle checkpoint; it does not generate candidates or certify the saddle.

Run a selected ts.gjf with `chemical.gaussian-input@1`, collecting `results/ts.chk`;
use the same method/basis/state/resources and `--validation saddle`. Inspect the raw
output and mode evidence before preparing IRC from the collected checkpoint:

```text
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.path-irc --version 1 --input spec=<branch-spec.json> --input checkpoint=<collected-ts.chk> --input-artifact <branch-spec-ref> --input-artifact <checkpoint-ref> --output <work_dir>/irc-request.json -- --max-points 50 --step-size 10 --recalc 10
```

Default IRC parameters (`LQA, CalcFC, MaxPoints=50, StepSize=10, Recalc=10`) keep
bidirectional validation fast and reliable for typical elementary steps, avoiding
Gaussian's default HPC corrector divergence in flat valleys (`Maximum number of
corrector steps exceeded`). Use `--algorithm hpc` or `--algorithm gs2` only when a
specific numerical diagnostic warrants it. Before spending bidirectional IRC budget
on an unscreened saddle candidate, inspect the imaginary mode displacement vector
(and run lightweight ±mode displacement optimizations when the mode character is
uncertain) so torsional or off-target saddles are filtered early. Once a path
descends smoothly out of the saddle region and reaches `MaxPoints`, inspect the
terminal accepted geometry, run a fast unconstrained endpoint `Opt Freq`, and verify
connectivity with `chemical.irc-check@1 --policy endpoint_relaxation` instead of
looping `IRC=Restart` or integrating hundreds of additional IRC points. For
bimolecular association/dissociation reactions, gas-phase IRC naturally terminates
in a non-covalent reactant/product complex rather than infinitely separated
fragments; verify fragment graph identity against the separated species rather than
expecting infinite separation in a single IRC run.

Always stage checkpoint dependencies under an explicit `.chk` filename (for example
`--dependency <collected-ts.chk>=ts.chk` with `%oldchk=ts.chk`, never a raw
extensionless artifact payload path, which can crash Gaussian `l1.exe`). In explicit
Gaussian IRC routes, always supply a force-constant source (`CalcFC`, `RCFC`,
`ReadCartesianFC`, `ReadFC`, `CalcAll`, or `FCCards`) unless using `Restart`, and
use singular `MaxCycle=N` (not `MaxCycles=N`).

IRC preparation supports the same explicit transformation contract regardless of
endpoint geometry strategy. It retains checkpoint bytes and digest and writes
forward.gjf/reverse.gjf with CalcFC and Geom=AllCheck, recalculating the Hessian at
the checkpoint geometry. It does not parse the binary checkpoint: verify its atom
order, method, charge/spin and producer evidence; it does not reuse a stored Hessian.
Submit and collect the preparation Job, then run each generated input using the
Gaussian Skill, staging ts.chk and selecting `--validation irc`.

Analyze the collected paths with `chemical.gaussian-evidence@1` and `chemical.irc-check@1`, using the selected source saddle and mapped endpoint materials. See [general checks](general_checks.md).
