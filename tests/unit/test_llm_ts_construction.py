"""Unit tests for LLM Code-as-Geometry primitives and attempt physical diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

np = pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "packs" / "chemical"
for _part in (PACK / "_shared", PACK / "scripts" / "candidate-generation" / "search"):
    if str(_part) not in sys.path:
        sys.path.insert(0, str(_part))

from attempt_diagnostics import diagnose  # noqa: E402
from attempt_diagnostics_cli import parse_arguments  # noqa: E402
from ts_geometry_primitives import (  # noqa: E402
    audit_ts_seed,
    connected_mobile_group,
    internal_angle,
    internal_dihedral,
    internal_distance,
    kabsch_align,
    mount_fragment,
    place_internal,
    pyramidalize_center,
    set_angle,
    set_dihedral,
    set_distance,
)


@pytest.mark.parametrize("distance,angle_deg,dihedral_deg", [
    (1.95, 107.0, 60.0),
    (2.20, 145.5, -125.0),
    (1.35, 90.0, 180.0),
    (2.50, 120.0, 0.0),
])
def test_place_internal_exact_roundtrip(distance, angle_deg, dihedral_deg):
    a = np.array([1.2, 0.8, -0.3])
    b = np.array([0.0, 0.0, 0.0])
    c = np.array([1.5, 0.0, 0.0])
    d = place_internal(a, b, c, distance, angle_deg, dihedral_deg)
    assert internal_distance(c, d) == pytest.approx(distance, abs=1e-9)
    assert internal_angle(b, c, d) == pytest.approx(angle_deg, abs=1e-9)
    measured = internal_dihedral(a, b, c, d)
    wrapped_diff = ((measured - dihedral_deg) + 180.0) % 360.0 - 180.0
    assert wrapped_diff == pytest.approx(0.0, abs=1e-9)


def test_mount_fragment_preserves_bent_fragment_internal_geometry():
    # Bent HO2 fragment (O1-O2-H ~ 104 deg); mount H onto a linear transfer axis without straightening O-O-H.
    ho2 = np.array([
        [0.0, 0.0, 0.0],            # O1
        [1.33, 0.0, 0.0],           # O2
        [1.33 - 0.97 * np.cos(np.radians(104.0)), 0.97 * np.sin(np.radians(104.0)), 0.0],  # H
    ])
    orig_oo = internal_distance(ho2[0], ho2[1])
    orig_oh = internal_distance(ho2[1], ho2[2])
    orig_ooh = internal_angle(ho2[0], ho2[1], ho2[2])

    mounted = mount_fragment(
        ho2,
        anchor_idx=2,
        axis_vector_local=ho2[2] - ho2[1],  # O2 -> H axis
        target_anchor=[2.0, 1.0, -0.5],
        target_axis=[0.0, 0.0, 1.0],
        twist_deg=45.0,
        ref_vector_local=ho2[0] - ho2[1],
        target_ref=[1.0, 0.0, 0.0],
    )
    assert mounted[2] == pytest.approx([2.0, 1.0, -0.5], abs=1e-9)
    assert internal_distance(mounted[0], mounted[1]) == pytest.approx(orig_oo, abs=1e-9)
    assert internal_distance(mounted[1], mounted[2]) == pytest.approx(orig_oh, abs=1e-9)
    assert internal_angle(mounted[0], mounted[1], mounted[2]) == pytest.approx(orig_ooh, abs=1e-9)
    # O2->H now points along +z.
    oh_axis = (mounted[2] - mounted[1]) / np.linalg.norm(mounted[2] - mounted[1])
    assert oh_axis == pytest.approx([0.0, 0.0, 1.0], abs=1e-9)


def test_kabsch_align_docks_multi_anchor_dienophile_rigidly():
    # Ethylene fragment: C0, C1 plus four hydrogens.
    ethylene = np.array([
        [-0.67, 0.0, 0.0],
        [0.67, 0.0, 0.0],
        [-1.23, 0.93, 0.0],
        [-1.23, -0.93, 0.0],
        [1.23, 0.93, 0.0],
        [1.23, -0.93, 0.0],
    ])
    # Target TS positions for C0, C1 and one H to orient the plane cleanly.
    targets = np.array([
        [0.0, 2.20, -0.67],
        [0.0, 2.20, 0.67],
        [0.93, 2.20, -1.23],
    ])
    aligned, rmsd = kabsch_align(ethylene, [0, 1, 2], targets)
    assert rmsd == pytest.approx(0.0, abs=1e-9)
    assert internal_distance(aligned[0], aligned[1]) == pytest.approx(internal_distance(ethylene[0], ethylene[1]), abs=1e-9)
    assert internal_angle(aligned[2], aligned[0], aligned[3]) == pytest.approx(
        internal_angle(ethylene[2], ethylene[0], ethylene[3]), abs=1e-9
    )


def test_pyramidalize_center_flattens_and_pyramidalizes_preserving_bonds():
    # Trigonal planar formaldehyde-like center at origin: C0, O1, H2, H3 in xy-plane.
    coords = np.array([
        [0.0, 0.0, 0.0],
        [1.21, 0.0, 0.0],
        [-0.55, 0.95, 0.0],
        [-0.55, -0.95, 0.0],
    ])
    pyr = pyramidalize_center(coords, 0, [1, 2, 3], apex_direction=[0.0, 0.0, 1.0], out_of_plane_deg=18.0)
    for idx in (1, 2, 3):
        assert internal_distance(pyr[0], pyr[idx]) == pytest.approx(internal_distance(coords[0], coords[idx]), abs=1e-9)
        assert pyr[idx, 2] < 0.0  # Tilted away from incoming +z nucleophile.
        angle_from_plane = np.degrees(np.arcsin(-pyr[idx, 2] / np.linalg.norm(pyr[idx])))
        assert angle_from_plane == pytest.approx(18.0, abs=1e-8)

    # Flattening back to 0 degrees recovers the planar geometry.
    flat = pyramidalize_center(pyr, 0, [1, 2, 3], apex_direction=[0.0, 0.0, 1.0], out_of_plane_deg=0.0)
    assert np.max(np.abs(flat[:, 2])) == pytest.approx(0.0, abs=1e-9)


def test_connected_mobile_group_and_ring_guard():
    # Chain 0-1-2-3 with branch 2-4
    edges = [(0, 1), (1, 2), (2, 3), (2, 4)]
    assert connected_mobile_group(5, edges, fixed_idx=1, mobile_seed_idx=2) == [2, 3, 4]
    # Add ring closure 4-0 -> cutting (1, 2) must raise unless allow_ring=True.
    ring_edges = edges + [(4, 0)]
    with pytest.raises(ValueError, match="ring"):
        connected_mobile_group(5, ring_edges, fixed_idx=1, mobile_seed_idx=2)
    assert connected_mobile_group(5, ring_edges, fixed_idx=1, mobile_seed_idx=2, allow_ring=True) == [0, 2, 3, 4]


def test_set_distance_angle_dihedral_exact_and_non_mutating():
    coords = np.array([
        [0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0],
        [1.5, 0.0, 0.0],
        [2.0, 1.0, 0.5],
    ])
    snap = coords.copy()
    c1 = set_distance(coords, 1, 2, 2.2, [2, 3])
    assert internal_distance(c1[1], c1[2]) == pytest.approx(2.2, abs=1e-9)
    c2 = set_angle(c1, 0, 1, 2, 115.0, [2, 3])
    assert internal_angle(c2[0], c2[1], c2[2]) == pytest.approx(115.0, abs=1e-9)
    c3 = set_dihedral(c2, 0, 1, 2, 3, -75.0, [3])
    assert internal_dihedral(c3[0], c3[1], c3[2], c3[3]) == pytest.approx(-75.0, abs=1e-9)
    assert np.array_equal(coords, snap)


def test_attempt_diagnostics_detects_reactant_collapse_and_spectator_mode():
    # SN2-like system: C, Cl (breaking), F (forming), H1, H2, H3.
    # Trajectory collapses back toward reactant: C-F recedes (2.1 -> 3.0 A), C-Cl shortens (2.2 -> 1.8 A).
    init = [
        [0.0, 0.0, 0.0],
        [2.2, 0.0, 0.0],
        [-2.1, 0.0, 0.0],
        [0.0, 1.08, 0.0],
        [0.0, -0.54, 0.94],
        [0.0, -0.54, -0.94],
    ]
    final = [
        [0.0, 0.0, 0.0],
        [1.8, 0.0, 0.0],
        [-3.0, 0.0, 0.0],
        [-0.35, 1.02, 0.0],
        [-0.35, -0.51, 0.88],
        [-0.35, -0.51, -0.88],
    ]
    # Imaginary mode 0: spectator H wagging; Imaginary mode 1: true C-F / C-Cl reaction mode.
    spectator_mode = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.7], [0.0, 0.5, 0.0], [0.0, -0.5, 0.0]]
    reaction_mode = [[0.7, 0.0, 0.0], [-0.4, 0.0, 0.0], [-0.4, 0.0, 0.0], [0.05, 0.0, 0.0], [0.05, 0.0, 0.0], [0.05, 0.0, 0.0]]
    # Gradient dE/dR pushing F further left (-x force -> +x gradient on F) and pulling Cl toward C.
    gradients = [[0.0, 0.0, 0.0], [0.05, 0.0, 0.0], [0.08, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    spec = {
        "schema_version": "chemical-attempt-diagnostics-input/1",
        "atom_ids": ["C", "Cl", "F", "H1", "H2", "H3"],
        "elements": ["C", "Cl", "F", "H", "H", "H"],
        "bond_changes": [
            {"atoms": ["C", "F"], "before": 0, "after": 1},
            {"atoms": ["C", "Cl"], "before": 1, "after": 0},
        ],
        "trajectory_coordinates": [init, final],
        "gradients": gradients,
        "energies_hartree": [-599.10, -599.14],
        "frequencies_cm-1": [-35.0, -480.0, 120.0],
        "normal_modes": [spectator_mode, reaction_mode, spectator_mode],
        "tracked_coordinates": [{"name": "attack_angle", "atoms": ["Cl", "C", "F"]}],
        "electronic": {"s2_actual": 0.25, "s2_expected": 0.0, "scf_converged": True, "opt_converged": False},
    }
    report = diagnose(spec)
    assert report["schema_version"] == "chemical-attempt-diagnostics/1"
    assert "all_bond_changes_receding_toward_reactant" in report["observation_tags"]
    assert "spectator_imaginary_mode_present" in report["observation_tags"]
    assert "reaction_center_imaginary_mode_present" in report["observation_tags"]
    assert "multiple_imaginary_modes_present" in report["observation_tags"]
    assert "elevated_spin_contamination" in report["observation_tags"]

    cf_row = report["bond_evolution"][0]
    assert cf_row["role"] == "forming"
    assert cf_row["direction"] == "receding"
    assert cf_row["trend"] == "toward_reactant"
    assert cf_row["force_tendency"] == "pushing_apart"

    assert len(report["imaginary_modes"]) == 2
    assert report["imaginary_modes"][0]["character_hint"] == "spectator_or_torsion_dominated"
    assert report["imaginary_modes"][1]["character_hint"] == "reaction_center_dominated"
    assert report["tracked_coordinate_evolution"][0]["initial"] == pytest.approx(180.0, abs=1e-6)
    assert report["energy_summary"]["trend"] == "decreasing"


def test_attempt_diagnostics_flags_unexpected_spectator_shift_and_cli_runs(tmp_path):
    # Declared reaction is C-F forming, while spectator O-H unexpectedly breaks (0.97 -> 1.80 A).
    init = [
        [0.0, 0.0, 0.0],   # C
        [2.2, 0.0, 0.0],   # F
        [0.0, 3.0, 0.0],   # O
        [0.0, 3.97, 0.0],  # H
    ]
    final = [
        [0.0, 0.0, 0.0],   # C
        [1.5, 0.0, 0.0],   # F (approaching -> toward product)
        [0.0, 3.0, 0.0],   # O
        [0.0, 4.80, 0.0],  # H (unexpectedly stretched by +0.83 A)
    ]
    spec = {
        "schema_version": "chemical-attempt-diagnostics-input/1",
        "atom_ids": ["C", "F", "O", "H"],
        "elements": ["C", "F", "O", "H"],
        "bond_changes": [{"atoms": ["C", "F"], "before": 0, "after": 1}],
        "initial_coordinates": init,
        "final_coordinates": final,
    }
    in_file = tmp_path / "diag.json"
    out_dir = tmp_path / "out"
    in_file.write_text(json.dumps(spec), encoding="utf-8")
    parsed = parse_arguments(["--input", str(in_file), "--output-dir", str(out_dir)])
    assert parsed.input == in_file
    proc = subprocess.run(
        [sys.executable, str(PACK / "scripts/candidate-generation/search/attempt_diagnostics.py"),
         "--input", str(in_file), "--output-dir", str(out_dir)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
    assert "all_bond_changes_advancing_toward_product" in result["observation_tags"]
    assert "unexpected_spectator_geometry_shift" in result["observation_tags"]
    assert any(row["atoms"] == ["O", "H"] and row["kind"] == "unexpected_bond_elongation_or_cleavage"
               for row in result["unintended_contacts_or_bond_shifts"])


def test_attempt_diagnostics_declared_closure_runs_isolated_from_source_tree(tmp_path):
    catalog = json.loads((PACK / "execution.json").read_text(encoding="utf-8"))
    entry = next(e for e in catalog["executors"] if e["id"] == "chemical.attempt-diagnostics" and e["version"] == "1")
    staged = tmp_path / "staged"
    for rel in entry["resources"]:
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((PACK / rel).read_bytes())
    spec = {
        "schema_version": "chemical-attempt-diagnostics-input/1",
        "atom_ids": ["A", "B"],
        "elements": ["C", "O"],
        "bond_changes": [{"atoms": ["A", "B"], "before": 0, "after": 1}],
        "seed_audit": {"reactant_coordinates": [[0., 0., 0.], [2.4, 0., 0.]]},
        "initial_coordinates": [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]],
        "final_coordinates": [[0.0, 0.0, 0.0], [1.9, 0.0, 0.0]],
    }
    in_file = tmp_path / "in.json"
    out_dir = tmp_path / "results"
    in_file.write_text(json.dumps(spec), encoding="utf-8")
    env = {"PATH": "", "PYTHONPATH": ":".join(str(staged / m) for m in entry["module_paths"])}
    proc = subprocess.run(
        [sys.executable, str(staged / entry["entry"]), "--input", str(in_file), "--output-dir", str(out_dir)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
    assert "seed_matches_reactant" in result["observation_tags"]
    assert result["bond_evolution"][0]["trend"] == "toward_product"
    assert "all_bond_changes_advancing_toward_product" in result["observation_tags"]


def _run_job(workspace_root: Path, request_payload: dict, node_id: str, timeout: float = 30.0) -> dict:
    import time
    from research_agent.application.api import execute

    receipt = execute("job_start", workspace_root, {**request_payload, "node_id": node_id})
    try:
        deadline = time.monotonic() + timeout
        state = "unknown"
        while time.monotonic() < deadline:
            state = execute("job_status", workspace_root, {"job_id": receipt["job_id"]})["state"]
            if state in {"succeeded", "failed", "cancelled", "timed_out"}:
                break
            time.sleep(0.05)
        assert state == "succeeded", f"job {receipt['job_id']} ended in state={state}"
        collected = execute("job_collect", workspace_root, {"job_id": receipt["job_id"]})
        assert collected["output_validation"]["complete"], collected["output_validation"]
        return collected
    finally:
        execute("job_cancel", workspace_root, {"job_id": receipt["job_id"]})


def _artifact_path(collected: dict, suffix: str) -> Path:
    item = next(a for a in collected["artifacts"] if a["provenance"]["source_path"].endswith(suffix))
    return Path(item["location"])


@pytest.mark.usefixtures("execution_target_fixture")
def test_e2e_code_as_geometry_preflight_qst3_and_attempt_diagnostics(tmp_path):
    """End-to-end 4-Job CoRAgent closed loop: Code-as-Geometry -> preflight -> QST3 -> attempt-diagnostics -> memory."""
    import os
    from research_agent.application.api import execute
    from research_agent.application.executors import prepare, prepare_script
    from tests.unit.test_job_recovery import workspace

    pytest.importorskip("rdkit")
    ws = tmp_path
    workspace(ws)
    target = {"platform": "local", "scheduler_entry": "main"}
    config = os.environ["CORAGENT_JOB_CONFIG"]

    # 0. Create Research Node with mechanistic framing plan.
    node = execute("research_create", ws, {
        "goal": "Locate Diels-Alder TS for 1,3-butadiene + ethylene via LLM Code-as-Geometry",
        "plan": "Compare concerted synchronous pericyclic TS (r_CC ~ 2.20 A) against stepwise diradical hypothesis.",
    })["node"]
    node_id = node["id"]

    # 1. Job 1: LLM-authored Code-as-Geometry task script using ts_geometry_primitives.py.
    builder = ws / "scripts" / "build_da_ts.py"
    builder.parent.mkdir(parents=True, exist_ok=True)
    builder.write_text(
        '''import argparse, json, sys
from pathlib import Path
import numpy as np
from rdkit import Chem
from rdkit.Chem import AllChem

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ts_geometry_primitives import internal_angle, internal_distance, kabsch_align, pyramidalize_center, unit


def build_scis_butadiene():
    mol = Chem.AddHs(Chem.MolFromSmiles("C=CC=C"))
    p = AllChem.ETKDGv3(); p.randomSeed = 7
    assert AllChem.EmbedMolecule(mol, p) == 0
    Chem.rdMolTransforms.SetDihedralDeg(mol.GetConformer(), 0, 1, 2, 3, 0.0)
    ff = AllChem.UFFGetMoleculeForceField(mol)
    ff.UFFAddTorsionConstraint(0, 1, 2, 3, False, -5.0, 5.0, 200.0)
    ff.Minimize(maxIts=500)
    conf = mol.GetConformer()
    els = [a.GetSymbol() for a in mol.GetAtoms()]
    xyz = np.array([[conf.GetAtomPosition(i).x, conf.GetAtomPosition(i).y, conf.GetAtomPosition(i).z]
                    for i in range(mol.GetNumAtoms())], float)
    bonds = [(b.GetBeginAtomIdx(), b.GetEndAtomIdx()) for b in mol.GetBonds()]
    return els, xyz, bonds


def embed(smiles, seed):
    mol = Chem.AddHs(Chem.MolFromSmiles(smiles))
    p = AllChem.ETKDGv3(); p.randomSeed = seed
    assert AllChem.EmbedMolecule(mol, p) == 0
    AllChem.UFFOptimizeMolecule(mol, maxIters=400)
    conf = mol.GetConformer()
    els = [a.GetSymbol() for a in mol.GetAtoms()]
    xyz = np.array([[conf.GetAtomPosition(i).x, conf.GetAtomPosition(i).y, conf.GetAtomPosition(i).z]
                    for i in range(mol.GetNumAtoms())], float)
    bonds = [(b.GetBeginAtomIdx(), b.GetEndAtomIdx()) for b in mol.GetBonds()]
    return els, xyz, bonds


def write_xyz(path, elements, coords, title):
    lines = [str(len(elements)), title] + [f"{el} {r[0]:.6f} {r[1]:.6f} {r[2]:.6f}" for el, r in zip(elements, coords)]
    path.write_text("\\n".join(lines) + "\\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", type=Path, required=True)
    out = ap.parse_args().output_dir
    out.mkdir(parents=True, exist_ok=True)
    d_el, d_xyz, d_bonds = build_scis_butadiene()
    e_el, e_xyz, e_bonds = embed("C=C", 11)
    c0, c1, c2, c3 = d_xyz[0], d_xyz[1], d_xyz[2], d_xyz[3]
    normal = unit(np.cross(c1 - c0, c2 - c1))
    mid = 0.5 * (c0 + c3)
    axis = unit(c3 - c0)
    ecc = internal_distance(e_xyz[0], e_xyz[1])
    span_diff = 0.5 * abs(internal_distance(c0, c3) - ecc)
    z_height = float(np.sqrt(max(1.5**2, 2.20**2 - span_diff**2)))
    t0 = mid - 0.5 * ecc * axis + z_height * normal
    t1 = mid + 0.5 * ecc * axis + z_height * normal
    outward = unit(mid - 0.5 * (c1 + c2))
    th = t0 + 0.9 * outward - 0.3 * axis
    e_docked, rmsd = kabsch_align(e_xyz, [0, 1, 2], [t0, t1, th])
    c0_n = [b if a == 0 else a for a, b in d_bonds if 0 in (a, b)]
    c3_n = [b if a == 3 else a for a, b in d_bonds if 3 in (a, b)]
    d_ts = pyramidalize_center(d_xyz, 0, c0_n, apex_direction=normal, out_of_plane_deg=10.0)
    d_ts = pyramidalize_center(d_ts, 3, c3_n, apex_direction=normal, out_of_plane_deg=10.0)
    els = d_el + e_el
    ts_xyz = np.vstack([d_ts, e_docked])
    r_xyz = np.vstack([d_xyz, e_docked + 2.3 * normal])
    e_prod, _ = kabsch_align(e_xyz, [0, 1, 2], [t0 - 0.65 * normal, t1 - 0.65 * normal, th - 0.65 * normal])
    p_xyz = np.vstack([d_ts, e_prod])
    write_xyz(out / "ts_guess.xyz", els, ts_xyz, "Diels-Alder LLM Code-as-Geometry TS guess")
    write_xyz(out / "reactant.xyz", els, r_xyz, "Diels-Alder reactant complex")
    write_xyz(out / "product.xyz", els, p_xyz, "Diels-Alder product seed")
    off = len(d_el)
    bonded = [[a, b] for a, b in d_bonds] + [[a + off, b + off] for a, b in e_bonds]
    safety = {
        "schema_version": "chemical-geometry-safety-input/1", "profile": "ts_candidate",
        "elements": els, "coordinates": [[float(v) for v in r] for r in ts_xyz],
        "bonded_pairs": bonded, "reaction_pairs": [[0, 10], [3, 11]],
        "reference_coordinates": [[float(v) for v in r] for r in np.vstack([d_xyz, e_docked])],
    }
    (out / "safety_input.json").write_text(json.dumps(safety, indent=2) + "\\n")
    (out / "summary.json").write_text(json.dumps({
        "r1": internal_distance(ts_xyz[0], ts_xyz[10]),
        "r2": internal_distance(ts_xyz[3], ts_xyz[11]),
        "eno_cc_err": abs(internal_distance(e_docked[0], e_docked[1]) - ecc),
        "eno_hch_err": abs(internal_angle(e_docked[2], e_docked[0], e_docked[3]) - internal_angle(e_xyz[2], e_xyz[0], e_xyz[3])),
    }, indent=2) + "\\n")


if __name__ == "__main__":
    main()
''',
        encoding="utf-8",
    )
    prep1 = prepare_script(
        config, target, "structure", builder, ["--output-dir", "results"],
        dependencies=[f"{PACK / '_shared/ts_geometry_primitives.py'}=ts_geometry_primitives.py"],
        collect=[
            "results/summary.json", "results/safety_input.json",
            "results/ts_guess.xyz", "results/reactant.xyz", "results/product.xyz",
        ],
    )
    col1 = _run_job(ws, prep1, node_id)
    summary1 = json.loads(_artifact_path(col1, "/summary.json").read_text(encoding="utf-8"))
    assert 2.10 <= summary1["r1"] <= 2.35 and 2.10 <= summary1["r2"] <= 2.35
    assert summary1["eno_cc_err"] < 1e-8 and summary1["eno_hch_err"] < 1e-8

    # 2. Job 2: geometry-preflight (chemical.geometry-safety@1) on the scripted TS candidate.
    prep2 = prepare(config, target, "chemical.geometry-safety", "1", {"input": _artifact_path(col1, "/safety_input.json")})
    col2 = _run_job(ws, prep2, node_id)
    safety = json.loads(_artifact_path(col2, "/result.json").read_text(encoding="utf-8"))
    assert safety["verdict"] == "safe" and safety["hard_failures"] == [], safety

    # 3. Job 3: chemical.qst-prepare@1 (QST3) using canonical materials built from the scripted XYZs.
    from tests.unit.chemical_paths import configure
    configure()
    from ensemble_material import canonical
    from material import build_material

    def _import_xyz(path: Path) -> dict:
        text = path.read_text(encoding="utf-8")
        atom_count = int(text.splitlines()[0].strip())
        spec = {
            "schema_version": "chemical-material-input/1", "format": "xyz", "text": text,
            "atom_ids": [f"a{i+1}" for i in range(atom_count)],
            "charge": 0, "multiplicity": 1, "electronic_state": {"kind": "ground"},
        }
        return build_material(spec, canonical(spec))[0]

    r_mat = _import_xyz(_artifact_path(col1, "/reactant.xyz"))
    p_mat = _import_xyz(_artifact_path(col1, "/product.xyz"))
    ts_mat = _import_xyz(_artifact_path(col1, "/ts_guess.xyz"))
    mapping = [[a["atom_id"], a["atom_id"]] for a in r_mat["atoms"]]
    qst3_file = ws / "qst3.json"
    qst3_file.write_text(json.dumps({
        "schema_version": "chemical-qst-input/1",
        "reactant": r_mat, "product": p_mat, "mapping": mapping,
        "guess": ts_mat, "guess_mapping": mapping,
        "settings": {"method": "B3LYP", "basis": "6-31G(d)", "threads": 4, "memory_mb": 2048,
                     "timeout_seconds": 600, "solvent_model": "gas", "solvent": None},
    }), encoding="utf-8")
    prep3 = prepare(config, target, "chemical.qst-prepare", "1", {"input": qst3_file})
    col3 = _run_job(ws, prep3, node_id)
    gjf_text = _artifact_path(col3, "/ts.gjf").read_text(encoding="utf-8")
    assert "QST3" in gjf_text and gjf_text.count("\n0 1\n") == 3

    # 4. Job 4: chemical.attempt-diagnostics@1 on a simulated collapsed trajectory + imaginary modes.
    init_xyz = [a["coordinates"] for a in ts_mat["atoms"]]
    final_xyz = [a["coordinates"] for a in r_mat["atoms"]]
    n_atoms = len(init_xyz)
    spec_mode = [[0.0, 0.0, 0.0] for _ in range(n_atoms)]
    spec_mode[4] = [0.0, 0.0, 0.8]; spec_mode[5] = [0.0, 0.0, -0.6]
    rxn_mode = [[0.0, 0.0, 0.0] for _ in range(n_atoms)]
    rxn_mode[0] = [0.0, 0.0, 0.5]; rxn_mode[3] = [0.0, 0.0, 0.5]
    rxn_mode[10] = [0.0, 0.0, -0.5]; rxn_mode[11] = [0.0, 0.0, -0.5]
    diag_file = ws / "diag.json"
    diag_file.write_text(json.dumps({
        "schema_version": "chemical-attempt-diagnostics-input/1",
        "atom_ids": [a["atom_id"] for a in ts_mat["atoms"]],
        "elements": [a["element"] for a in ts_mat["atoms"]],
        "bond_changes": [{"atoms": ["a1", "a11"], "before": 0, "after": 1},
                         {"atoms": ["a4", "a12"], "before": 0, "after": 1}],
        "trajectory_coordinates": [init_xyz, final_xyz],
        "energies_hartree": [-234.120, -234.155],
        "frequencies_cm-1": [-42.0, -510.0, 180.0],
        "normal_modes": [spec_mode, rxn_mode, spec_mode],
        "electronic": {"s2_actual": 0.0, "s2_expected": 0.0, "scf_converged": True, "opt_converged": False},
    }), encoding="utf-8")
    prep4 = prepare(config, target, "chemical.attempt-diagnostics", "1", {"input": diag_file})
    col4 = _run_job(ws, prep4, node_id)
    diag = json.loads(_artifact_path(col4, "/result.json").read_text(encoding="utf-8"))
    assert "all_bond_changes_receding_toward_reactant" in diag["observation_tags"]
    assert "spectator_imaginary_mode_present" in diag["observation_tags"]
    assert "reaction_center_imaginary_mode_present" in diag["observation_tags"]

    # 5. Record counterfactual reflection in Research Memory and verify retrieval via research_search.
    execute("research_update", ws, {
        "node_id": node_id,
        "note": "Counterfactual reflection: initial Diels-Alder guess receded toward reactant; shorten C1-C6/C4-C5 to 2.05 A.",
    })
    found = execute("research_search", ws, {"query": "Counterfactual reflection"})
    assert found["records"] and found["total"] >= 1, found


def test_audit_ts_seed_checks_final_geometry_and_spectator_drift():
    ref = np.array([[0., 0., 0.], [1., 0., 0.], [3., 0., 0.], [4., 0., 0.]])
    pairs = dict(breaking=[(0, 1)], forming=[(1, 2)], spectators=[(2, 3)])
    candidate = ref.copy()
    candidate[1, 0] += 0.4
    assert [r["status"] for r in audit_ts_seed(ref, candidate + 4, **pairs)] == ["consistent"] * 3
    candidate[1, 0] -= 0.6  # A later edit undid the original intent.
    candidate[3, 0] += 0.4
    rows = audit_ts_seed(ref, candidate, **pairs)
    assert [r["status"] for r in rows] == ["reversed", "reversed", "distorted"]
    assert rows[0]["delta"] == pytest.approx(0.2)
    assert audit_ts_seed(ref, ref, **pairs)[0]["status"] == "unchanged"
    assert json.loads(json.dumps(rows)) == rows


@pytest.mark.parametrize("kwargs", [
    {}, {"forming": [(0, 0)]}, {"breaking": [(0, 2)]},
    {"forming": [(1, 0)], "spectators": [(0, 1)]},
    {"forming": [(0, 1)], "direction_tol": float("nan")},
])
def test_audit_ts_seed_rejects_ambiguous_inputs(kwargs):
    xyz = [[0, 0, 0], [1, 0, 0]]
    with pytest.raises(ValueError):
        audit_ts_seed(xyz, xyz, **kwargs)
    with pytest.raises(ValueError, match="atom count"):
        audit_ts_seed(xyz, xyz[:1], breaking=[(0, 1)])


def _transfer():
    return {
        "schema_version": "chemical-attempt-diagnostics-input/1",
        "atom_ids": ["donor", "proton", "acceptor"],
        "elements": ["O", "H", "N"],
        "bond_changes": [{"atoms": ["donor", "proton"], "before": 1, "after": 0},
                         {"atoms": ["proton", "acceptor"], "before": 0, "after": 1}],
        "initial_coordinates": [[0, 0, 0], [1.3, 0, 0], [2.65, 0, 0]],
        "seed_audit": {"reactant_coordinates": [[0, 0, 0], [1, 0, 0], [2.65, 0, 0]]},
    }


def test_seed_audit_reads_solver_geometry_and_groups_rigid_repeats():
    spec = _transfer()
    request = spec["seed_audit"]
    request["previous_seeds"] = {"old": [[1, 0, 0], [1, 1, 0], [1, 2.65, 0]]}
    block = "renamed\n\n0 1\nO 0 0 0\nH 1 0 0\nN 2.65 0 0\n\n"
    request["gaussian_input"] = "%chk=new.chk\n# opt=ts\n\n" + block
    audit = diagnose(spec)["seed_audit"]
    assert set(audit["review_flags"]) == {"seed_matches_reactant", "seed_repeats_previous",
                                          "solver_seed_mismatch", "seed_pair_unchanged"}
    assert audit["comparisons"]["old"]["max_displacement"] < 1e-8
    request["gaussian_input"] = "# opt=(calcfc,\n QST3)\n\n" + block * 2 + block.replace("H 1 ", "H 1.3 ")
    assert diagnose(spec)["seed_audit"]["review_flags"] == []
    request["gaussian_input"] = ("# opt=ts\n \n" + block.replace("renamed", "QST2 comparison")).replace("\n", "\r\n")
    assert "seed_matches_reactant" in diagnose(spec)["seed_audit"]["review_flags"]
    request["gaussian_input"] = "# opt=qst2\n\n" + block * 2
    with pytest.raises(ValueError, match="QST2"):
        diagnose(spec)
    request["gaussian_input"] = "# opt=ts\n\n" + block.replace("N 2.65", "O 2.65")
    with pytest.raises(ValueError, match="element order"):
        diagnose(spec)


def test_seed_audit_flags_incomplete_or_reversed_transfer_and_clashes():
    spec = _transfer()
    spec["bond_changes"].reverse()
    assert diagnose(spec)["seed_audit"]["review_flags"] == []
    for row in spec["bond_changes"]:
        row["before"], row["after"] = row["after"], row["before"]
    assert {"seed_pair_reversed", "review_hydrogen_ownership"} <= set(diagnose(spec)["observation_tags"])
    spec["bond_changes"].pop()
    spec["initial_coordinates"][1][0] = 0.05
    assert {"unsafe_seed_geometry", "review_hydrogen_ownership"} <= set(diagnose(spec)["observation_tags"])


@pytest.mark.parametrize("invalid", [{"spectators": None}, {"spectators": [1]}, {"previous_seeds": {" ": []}}])
def test_seed_audit_rejects_malformed_comparisons(invalid):
    spec = _transfer()
    spec["seed_audit"].update(invalid)
    with pytest.raises(ValueError, match="spectators|previous_seeds"):
        diagnose(spec)


def test_seed_audit_identifies_each_hydrogen_with_its_own_reason():
    spec = _transfer()
    spec["atom_ids"].append("second")
    spec["elements"].append("H")
    spec["initial_coordinates"].append([0, 1, 0])
    spec["seed_audit"]["reactant_coordinates"].append([0, 1, 0])
    for change in spec["bond_changes"]:
        change["before"], change["after"] = change["after"], change["before"]
    spec["bond_changes"].append({"atoms": ["donor", "second"], "before": 1, "after": 0})
    audit = diagnose(spec)["seed_audit"]
    assert audit["review_flags"].count("review_hydrogen_ownership") == 1
    assert audit["hydrogen_issues"] == [
        {"atom_id": "proton", "reason": "reactant_donor_not_closer_than_acceptor"},
        {"atom_id": "second", "reason": "expected_one_breaking_and_one_forming_bond"},
    ]


@pytest.mark.parametrize("units", ["Units=Angstrom", "UNITS=(Angstrom, Deg)", "units = (Rad,\n Angstrom)"])
def test_seed_audit_explicit_angstroms(units):
    spec = _transfer()
    spec["seed_audit"]["gaussian_input"] = f"# {units} opt=ts\n\nTS\n\n0 1\nO 0 0 0\nH 1.3 0 0\nN 2.65 0 0\n\n"
    audit = diagnose(spec)["seed_audit"]
    assert audit["hydrogen_issues"] == audit["review_flags"] == []


@pytest.mark.parametrize("units", ["Bohr", "(Bohr,Deg)", "(Angstrom,Bohr)", "Angstrom Units=Bohr", "unknown"])
def test_seed_audit_rejects_non_angstrom_or_ambiguous_units(units):
    spec = _transfer()
    spec["seed_audit"]["gaussian_input"] = f"# Units={units}\n\nTS\n\n0 1\nO 0 0 0\nH 1.3 0 0\nN 2.65 0 0\n\n"
    with pytest.raises(ValueError, match="angstrom"):
        diagnose(spec)
