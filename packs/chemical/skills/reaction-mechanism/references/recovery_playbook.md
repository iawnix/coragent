# Recovery playbook

Use failure evidence to revise a hypothesis, not to silently retry the same
input. Each retry should change a declared variable or add evidence.

Read the earliest specific Gaussian failure before interpreting a trailing Link 9999 or signal. Distinguish a Hessian index check during optimization from a converged frequency calculation. Keep negative results and group numerical retries under the same hypothesis. Before stopping, explain other routes and remaining resources using [recovery and stopping](reaction_investigation.md).

| Observation | First interpretation | Useful next action |
| --- | --- | --- |
| Link 101 RedCar or clashing interpolation | Check the map, conformer and reaction center | Rebuild with internal coordinates, a restrained scan or a path method before refinement |
| Wrong negative eigenvalue count or all real frequencies | Review curvature or a minimum | Inspect trajectory and Hessian, then select a displaced candidate or a path peak |
| Torsional or wrong imaginary mode | Compare displacements with intended bond changes | Revise the conformation or mechanism and seed |
| IRC reaches MaxPoints or both directions appear alike | Check accepted points and trajectory | Relax and identify endpoints where justified. Revisit the mode if both reach the same basin |
| `atomic_clash` or catastrophic overlap | Rigid placement entered a nonreactive contact | Increase distance, sample another face/cone, or use another conformer |
| Mobile fragment is far away after pose generation | Fixed/mobile role or local frame is unsuitable | Inspect `reactive-sites`, reverse the fragment role hypothesis, and regenerate |
| `multi_pair_rigid_fit_residual` | Requested contacts cannot be made by one rigid pose | Split the hypothesis, change the distance set, or use a flexible constrained scan |
| Constrained xTB point collapses outside tolerance | Restraint is too weak or the pose is not chemically supported | Increase the restraint only within the declared budget, change the pose, or retain the point as rejected |
| Unconstrained optimization returns separated reactants | The TS-directed coordinate was released too early | Return to a constrained point or a short relaxed scan |
| QST/NEB immediately breaks or makes unrelated bonds | Endpoints or initial images are incompatible | Recheck mapping, reaction-center distances and endpoint conformers before another path run |
| One candidate succeeds while alternatives fail | Evidence favors one basin but does not prove uniqueness | Preserve failed alternatives and compare their diagnostics in the research report |
| No site is chemically supported | Explicit bond changes or product mapping are missing | Use `chemical.reaction@1`, ask for the missing mapping, or keep the center unresolved |

Never convert a tool's `safe` verdict into a TS claim. A safe pose is only a
candidate geometry suitable for the next calculation.
