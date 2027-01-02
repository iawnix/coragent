# Call cards

These cards describe tool selection and interpretation. Replace paths with the
absolute `work_dir` returned by `research_create` or `research_read`, and bind
the input Artifact when submitting the request.

## Analyze mapped reaction sites

Use when a `chemical-material/1` and explicit mapped bond changes exist.

```text
chemical.reactive-sites@1
input=input.json
```

Replace each material placeholder with the complete collected `chemical.material@1` object, including `atom_order`, `arrangement` and `fragments`. Use the actual local atom IDs. The example assumes C, F and Cl are those IDs.

```json
{
  "schema_version": "chemical-reactive-sites/1",
  "material": {"schema_version": "chemical-material/1"},
  "bond_changes": [
    {"atoms": ["C", "F"], "before": 0, "after": 1},
    {"atoms": ["C", "Cl"], "before": 1, "after": 0}
  ],
  "reaction_family": "sn2"
}
```

Use the returned `sites[*].hypotheses` as explicit alternatives for pose
generation. `opposite_face` is an exploration alternative, not a claim that the
reaction is stereochemically ambiguous.

## Generate poses

For this single forming bond, select a returned `site` and reuse the exact `material` that produced it. Check its digest against `material_sha256`. Build the `chemical.reactive-pose@1` input in the same coordinate frame. A single atom needs only one twist.

```python
h = site["hypotheses"][0]
pose = {
    "schema_version": "chemical-reactive-pose/1",
    "material": material,
    "bond_changes": [{"atoms": site["reaction_center"]["forming_pair"], "before": 0, "after": 1}],
    "sampling": {"direction": h["direction"], "cone_degrees": h["cone_degrees"],
                 "distances": [[h["distance_angstrom"]]], "twists": [0]}
}
```

Inspect both accepted and rejected poses. For the scan below, use the selected `candidates[i].material` and retain the source artifacts. A clashing opposite face may be rejected.

## Constrained preoptimization

Use `chemical.scan-xtb@1` with one scan axis and one target value to relax a
pose while retaining its reaction coordinate. The axis uses local atom IDs:

```json
{
  "schema_version": "chemical-scan-input/1",
  "material": {"schema_version": "chemical-material/1"},
  "settings": {
    "method": "gfn2", "threads": 2, "timeout_seconds": 600,
    "solvent_model": "gas", "solvent": null, "opt_level": "tight",
    "force_constant": 1.0
  },
  "axes": [{
    "kind": "distance", "atoms": ["C", "F"],
    "values": [2.2], "unit": "angstrom", "tolerance": 0.08
  }]
}
```

Read `points[*].actual`, `deviations`, `status`, `energy_hartree` and
`evidence`. A failed or collapsed point is a reason to change the pose,
conformer or constraint hypothesis; it is not evidence that the reaction is
impossible. Keep the constrained geometry's candidate lineage when handing it
to QST or NEB.

## Continue to a path search

Use QST when mapped product and guess correspondence are explicit. Use a
relaxed scan when one or two coordinates are the main uncertainty. Use ASE NEB
only after endpoints are compatible and the initial images preserve the intended
reaction-center changes. See [path search](path_search.md) for the exact contract.

## Generic Job invocation

Prepare each declared executor with the generic executor CLI, then submit its
`request_file` and `request_sha256` with `node_id` to `job_start`. Do not call
scientific scripts with the control-plane Python. Collect the terminal result
and inspect it before choosing the next hypothesis.
