# Reaction-search task interface

Candidate generation and transition-state validation exchange one declared
elementary-step interface. The interface is a research contract, not a
reaction-name registry.

## Input contract

Every operation receives a declared step containing:

- mapped reactant and product identities, including fragments and atom order;
- charge, multiplicity and electronic-state declaration;
- explicit bond changes, and explicit mapped hydrogen changes when a hydrogen
  trajectory matters;
- a candidate or saddle geometry with its source Artifact and method metadata;
- the requested operation and its evidence limits.

The input may be incomplete. An unresolved reaction center is recorded as
unresolved and is not silently inferred from a geometry.

## Operation boundaries

| Operation | Owns | Does not own |
| --- | --- | --- |
| Candidate generation | Constructing bounded geometries, scans, QST, NEB or orientation samples and recording provenance | Saddle-point certification, endpoint basin assignment or mechanism conclusions |
| Validation, including IRC | Checking stationary-point, mode, state, geometry, stereochemical and bidirectional connectivity evidence | Generating a candidate or choosing a method |

`reaction-mechanism` may call a Gaussian, xTB or ASE backend through a Job.
`validation-energetics` may prepare and run IRC through a Gaussian backend or another
justified runner, and consume normalized evidence from any supported backend. The backend determines
input and parser limits; the operation Skill determines the scientific question.

## Output contract

Each operation emits a provenance-bound Artifact or Result that records the
declared step, source identities, method/backend, settings, status, evidence
observed and limitations. A generated geometry is a candidate fact. A successful
calculation is execution evidence. A scientific verdict is emitted only by the
operation's documented evidence checks.

## Endpoint preflight for paired endpoints

For reactant-only exploration, sample conformers, poses or scans using declared hypotheses. Leave product correspondence and balance unresolved. Do not fabricate a product or use QST or NEB without compatible endpoints.

Once both sides have XYZ data, before proposing an endpoint map, a TS seed or an input-invalid stopping reason,
run `chemical.endpoint-balance@1` on the exact endpoint text that will be used
for the calculation. The executor returns an immutable
`chemical-endpoint-balance/1` report with per-file hashes and aggregate element
counts. Treat `verdict=mismatch` as a diagnostic finding that requires review.
Do not infer elemental balance by counting coordinate rows in the model context.
The report is required evidence for any conclusion that endpoint nuclei are not
conserved.

The input is a JSON object. `content` must be the exact single-frame XYZ text
captured from the endpoint source, including its atom count and coordinates.
Use a deterministic file-to-JSON step or an artifact reader to populate it
instead of retyping coordinates in the model response. `topology` is `M->N`
and must match the number of entries in the two arrays.

```json
{
  "schema_version": "chemical-endpoint-balance-input/1",
  "topology": "2->1",
  "reactants": [
    {"name": "fragment_a.xyz", "content": "2\nfragment A\nC 0 0 0\nH 0 0 1\n"},
    {"name": "fragment_b.xyz", "content": "1\nfragment B\nH 0 1 0\n"}
  ],
  "products": [
    {"name": "product.xyz", "content": "3\nproduct\nC 0 0 0\nH 0 0 1\nH 0 1 0\n"}
  ]
}
```

The result has schema `chemical-endpoint-balance/1`. It records the SHA-256
of every captured content string, per-endpoint counts, aggregate counts and a
`balanced` or `mismatch` verdict. Leading or trailing blank lines are accepted,
while truncated or multi-frame XYZ text is rejected.
