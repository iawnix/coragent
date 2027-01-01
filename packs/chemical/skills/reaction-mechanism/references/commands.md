# Operation entrypoints (reaction-mechanism)

[Chinese version](commands.zh-CN.md)

| Executor | Backend | Entrypoint | CLI |
| --- | --- | --- | --- |
| `chemical.endpoint-balance@1` | `structure` | `../../scripts/validation/endpoint_balance.py` | `../../scripts/validation/endpoint_balance_cli.py` |
| `chemical.attempt-diagnostics@1` | `structure` | `../../scripts/candidate-generation/search/attempt_diagnostics.py` | `../../scripts/candidate-generation/search/attempt_diagnostics_cli.py` |
| `chemical.crossing-check@1` | `structure` | `../../scripts/surface-crossing/crossing.py` | `../../scripts/surface-crossing/crossing_cli.py` |
| `chemical.gradient-gaussian@1` | `path_gaussian` | `../../scripts/candidate-generation/backends/gaussian_path.py` | `../../scripts/candidate-generation/search/search_cli.py` |
| `chemical.gradient-xtb@1` | `path_xtb` | `../../scripts/candidate-generation/search/search.py` | `../../scripts/candidate-generation/search/search_cli.py` |
| `chemical.mecp-gaussian@1` | `path_gaussian` | `../../scripts/surface-crossing/crossing.py` | `../../scripts/surface-crossing/crossing_cli.py` |
| `chemical.neb-gaussian@2` | `path_gaussian` | `../../scripts/candidate-generation/neb/ase_search.py` | `../../scripts/candidate-generation/neb/ase_cli.py` |
| `chemical.neb-xtb@2` | `path_xtb` | `../../scripts/candidate-generation/neb/ase_search.py` | `../../scripts/candidate-generation/neb/ase_cli.py` |
| `chemical.path-candidates@1` | `structure` | `../../scripts/candidate-generation/path/prepare_path.py` | `../../scripts/candidate-generation/path/cli.py` |
| `chemical.pathway-check@1` | `structure` | `../../scripts/reaction-investigation/pathway_job.py` | `../../scripts/reaction-investigation/pathway_cli.py` |
| `chemical.qst-prepare@1` | `structure` | `../../scripts/candidate-generation/search/search.py` | `../../scripts/candidate-generation/search/search_cli.py` |
| `chemical.reactive-geometry@1` | `structure` | `../../scripts/reactive-geometry/reactive_geometry.py` | `../../scripts/reactive-geometry/reactive_cli.py` |
| `chemical.reactive-pose@1` | `structure` | `../../scripts/reactive-geometry/reactive_pose.py` | `../../scripts/reactive-geometry/pose_cli.py` |
| `chemical.reactive-sites@1` | `structure` | `../../scripts/reactive-geometry/reactive_sites.py` | `../../scripts/reactive-geometry/reactive_sites_cli.py` |
| `chemical.scan-gaussian@1` | `path_gaussian` | `../../scripts/candidate-generation/search/search.py` | `../../scripts/candidate-generation/search/search_cli.py` |
| `chemical.scan-xtb@1` | `path_xtb` | `../../scripts/candidate-generation/search/search.py` | `../../scripts/candidate-generation/search/search_cli.py` |
| `chemical.search-recovery@1` | `structure` | `../../scripts/candidate-generation/search/recovery_cli.py` | `../../scripts/candidate-generation/search/recovery_cli.py` |
