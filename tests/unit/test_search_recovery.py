import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.chemical_paths import configure

configure()
from recovery import decide


def spec(route="qst3", primary="optimization_limit", *, status="failed"):
    return {
        "schema_version": "chemical-search-recovery-input/1",
        "attempt": {
            "id": "attempt-1",
            "input_sha256": "sha256:" + "a" * 64,
            "evidence_refs": ["artifact:diagnosis-1"],
            "route": route,
            "status": status,
            "diagnosis": {"primary": primary, "events": [primary]},
        },
        "context": {
            "mapping": "verified",
            "endpoint_compatibility": "verified",
            "geometry_preflight": "passed",
            "endpoints_minima": "verified",
            "reaction_coordinates": [{"kind": "distance", "atoms": ["atom_1", "atom_2"]}],
            "candidate": {"available": False, "geometry_safe": False, "finite_gradients": False},
        },
        "policy": {
            "allowed_routes": ["qst3", "qst2", "scan-xtb", "scan-gaussian", "neb-xtb", "neb-gaussian", "direct-ts"],
            "attempted_routes": [route],
            "max_jobs": 6,
            "jobs_used": 1,
        },
    }


def test_qst3_coordinate_failure_degrades_to_qst2():
    result = decide(spec(primary="coordinate_transform"))
    assert result["status"] == "auto_continue"
    assert result["next_route"] == "qst2"
    assert result["parent_attempt_id"] == "attempt-1"
    assert "remove_intermediate_guess" in result["changed_variables"]


def test_skill_route_preference_can_choose_scan_before_qst_fallback():
    value = spec(primary="coordinate_transform")
    value["policy"]["route_preferences"] = ["scan-xtb", "qst2"]
    result = decide(value)
    assert result["next_route"] == "scan-xtb"
    assert result["reason"] == "caller_strategy_preference_with_verified_prerequisites"
    assert "declared_route_preference" in result["requires"]


def test_route_preference_preserves_qst2_priority_after_qst3_failure():
    value = spec(primary="coordinate_transform")
    value["policy"]["route_preferences"] = ["qst2", "scan-xtb"]
    result = decide(value)
    assert result["next_route"] == "qst2"
    assert result["changed_variables"] == ["remove_intermediate_guess", "use_qst2_endpoint_interpolation"]


def test_route_preference_uses_qst3_for_a_checked_seed():
    value = spec(route="qst2", primary="coordinate_transform")
    value["policy"]["route_preferences"] = ["qst3", "scan-xtb"]
    value["context"]["candidate"] = {"available": True, "geometry_safe": True, "finite_gradients": False}
    result = decide(value)
    assert result["next_route"] == "qst3"
    assert "available_safe_ts_seed" in result["requires"]


@pytest.mark.parametrize("route", ["neb-xtb", "neb-gaussian"])
def test_route_preference_uses_neb_only_with_verified_endpoint_evidence(route):
    value = spec(route="qst2", primary="optimization_limit")
    value["policy"]["route_preferences"] = [route, "scan-xtb"]
    result = decide(value)
    assert result["next_route"] == route
    value["context"]["endpoints_minima"] = "unknown"
    assert decide(value)["next_route"] == "scan-xtb"


@pytest.mark.parametrize("preferences", [["scan-xtb", "scan-xtb"], ["unsupported"], "scan-xtb"])
def test_route_preference_validation_rejects_bad_values(preferences):
    value = spec()
    value["policy"]["route_preferences"] = preferences
    with pytest.raises(ValueError, match="route_preferences"):
        decide(value)


def test_route_preference_cannot_bypass_scan_prerequisites():
    value = spec(primary="coordinate_transform")
    value["policy"]["route_preferences"] = ["scan-xtb"]
    value["context"]["geometry_preflight"] = "failed"
    result = decide(value)
    assert result["next_route"] == "qst2"


def test_qst2_numerical_failure_degrades_to_bounded_xtb_scan():
    result = decide(spec(route="qst2", primary="scf_convergence"))
    assert result["status"] == "auto_continue"
    assert result["next_route"] == "scan-xtb"
    assert "declared_reaction_coordinate" in result["requires"]


def test_scan_candidate_promotes_to_direct_ts():
    value = spec(route="scan-xtb", primary="optimization_limit")
    value["context"]["candidate"] = {"available": True, "geometry_safe": True, "finite_gradients": True}
    result = decide(value)
    assert result["status"] == "auto_continue"
    assert result["next_route"] == "direct-ts"


def test_scan_without_candidate_uses_neb_only_with_verified_endpoints():
    value = spec(route="scan-xtb", primary="optimization_limit")
    result = decide(value)
    assert result["next_route"] == "neb-xtb"
    value["context"]["endpoints_minima"] = "unknown"
    result = decide(value)
    assert result["status"] == "needs_review"
    assert result["next_route"] is None


@pytest.mark.parametrize("diagnostic", ["input_syntax", "mapping_mismatch", "route_mismatch", "execution_error"])
def test_input_and_execution_failures_never_degrade(diagnostic):
    result = decide(spec(primary=diagnostic))
    assert result["status"] == "needs_review"
    assert result["next_route"] is None


def test_bare_solver_signal_requires_review():
    result = decide(spec(primary="segmentation"))
    assert result["status"] == "needs_review"
    assert result["reason"] == "solver_crash_requires_review"


def test_unknown_job_requires_reconciliation():
    value = spec(primary="unknown_job", status="unknown")
    result = decide(value)
    assert result["status"] == "needs_review"
    assert result["reason"] == "reconcile_required"


def test_route_loop_and_budget_are_exhausted():
    value = spec(route="qst3", primary="optimization_limit")
    value["policy"]["attempted_routes"].append("qst2")
    result = decide(value)
    assert result["status"] == "auto_continue"
    assert result["next_route"] == "scan-xtb"
    value["policy"]["jobs_used"] = value["policy"]["max_jobs"]
    assert decide(value)["status"] == "exhausted"


def test_cli_writes_new_decision_directory(tmp_path):
    from recovery_cli import parse_arguments, run

    source = tmp_path / "input.json"
    source.write_text(json.dumps(spec()), encoding="utf-8")
    output = tmp_path / "results"
    result = run(parse_arguments(["--input", str(source), "--output-dir", str(output)]))
    assert result["next_route"] == "qst2"
    assert json.loads((output / "result.json").read_text(encoding="utf-8")) == result


def test_cli_run_imports_shared_helpers_without_pythonpath(tmp_path, monkeypatch):
    from recovery_cli import parse_arguments, run

    source = tmp_path / "input.json"
    source.write_text(json.dumps(spec()), encoding="utf-8")
    output = tmp_path / "results"
    monkeypatch.setattr(sys, "path", [item for item in sys.path if "_shared" not in item])
    assert run(parse_arguments(["--input", str(source), "--output-dir", str(output)]) )["next_route"] == "qst2"


@pytest.mark.usefixtures("execution_target_fixture")
def test_registered_recovery_executor_prepares_a_pinned_job(tmp_path):
    from research_agent.application.executors import prepare

    source = tmp_path / "input.json"
    source.write_text(json.dumps(spec()), encoding="utf-8")
    request = prepare(os.environ["CORAGENT_JOB_CONFIG"], {'platform': 'local', 'scheduler_entry': 'main'}, "chemical.search-recovery", "1", {"input": source})
    assert request["metadata"]["executor"] == {"id": "chemical.search-recovery", "version": "1"}
    assert request["outputs"] == [{"path": "results", "recursive": True, "required": False, "min_bytes": 0},
                                  {"path": "results/result.json", "required": True, "min_bytes": 2,
                                   "media_type": "application/json"}]

    stage = tmp_path / "stage"
    for row in request["inputs"]:
        target = stage / row["destination"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(row["source"], target)
    subprocess.run(request["command"], cwd=stage, check=True, timeout=30)
    assert json.loads((stage / "results/result.json").read_text()) == decide(spec())


def test_recovery_normalizes_legacy_digests_without_mutating_the_attempt():
    value = spec()
    value["attempt"]["input_sha256"] = "a" * 64
    assert decide(value)["parent_input_sha256"] == "sha256:" + "a" * 64
    assert value["attempt"]["input_sha256"] == "a" * 64
    for invalid in ("a" * 63, "sha256:" + "A" * 64, "sha256:sha256:" + "a" * 64, None):
        value["attempt"]["input_sha256"] = invalid
        with pytest.raises(ValueError, match="sha256:"):
            decide(value)


@pytest.mark.parametrize("suffix", ["", ".zh-CN"])
def test_documented_recovery_input_is_executable(suffix):
    directory = Path(__file__).resolve().parents[2] / "packs/chemical/skills/validation-energetics/references"
    text = (directory / f"search_recovery{suffix}.md").read_text()
    value = json.loads(text.split("```json", 1)[1].split("```", 1)[0])
    decision = decide(value)
    assert decision["parent_input_sha256"] == value["attempt"]["input_sha256"]
    assert decision["next_route"] == "scan-xtb"
    del value["attempt"]["diagnosis"]["events"]
    assert decide(value) == decision
