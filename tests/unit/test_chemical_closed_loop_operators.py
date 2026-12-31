"""Deterministic unit tests for shared workflow_ops and closed-loop xTB, Gaussian, and PySCF operators."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
SHARED_DIR = ROOT / "packs/chemical/_shared"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_workflow_ops_prfo_converges_analytic_saddle_and_boltzmann_ensemble(tmp_path: Path):
    ops = _load_module("workflow_ops_test", SHARED_DIR / "workflow_ops.py")

    # 3-atom triatomic internal potential with exact first-order saddle at r12=2.0, r23=2.0, angle=90 deg (planar)
    # Maximize along antisymmetric stretch (r12 - r23), minimize along symmetric stretch (r12 + r23 - 4.0) and bend
    def potential(coords):
        r12 = np.linalg.norm(coords[1] - coords[0])
        r23 = np.linalg.norm(coords[2] - coords[1])
        r13 = np.linalg.norm(coords[2] - coords[0])
        # Saddle at r12 = 2.0, r23 = 2.0, r13 = 2.828427 (right triangle)
        s_sym = 0.5 * (r12 + r23) - 2.0
        s_asym = 0.5 * (r12 - r23)
        s_bend = r13 - math.sqrt(8.0)
        return 0.5 * (2.0 * s_sym * s_sym - 0.8 * s_asym * s_asym + 1.5 * s_bend * s_bend)

    def fd_grad_hess(coords, eps=1e-4):
        flat = coords.reshape(-1)
        n = len(flat)
        g = np.zeros(n)
        for i in range(n):
            p = flat.copy(); p[i] += eps
            m = flat.copy(); m[i] -= eps
            g[i] = (potential(p.reshape(coords.shape)) - potential(m.reshape(coords.shape))) / (2 * eps)
        h = np.zeros((n, n))
        for i in range(n):
            for j in range(i, n):
                pp = flat.copy(); pp[i] += eps; pp[j] += eps
                pm = flat.copy(); pm[i] += eps; pm[j] -= eps
                mp = flat.copy(); mp[i] -= eps; mp[j] += eps
                mm = flat.copy(); mm[i] -= eps; mm[j] -= eps
                val = (
                    potential(pp.reshape(coords.shape))
                    - potential(pm.reshape(coords.shape))
                    - potential(mp.reshape(coords.shape))
                    + potential(mm.reshape(coords.shape))
                ) / (4 * eps * eps)
                h[i, j] = h[j, i] = val
        return g, h

    # Start perturbed away from the saddle
    coords = np.array([[0.0, 0.0, 0.0], [2.15, 0.0, 0.0], [2.05, 1.85, 0.0]], dtype=float)
    hess = None
    prev_c = prev_g = None
    for step in range(15):
        g, h_exact = fd_grad_hess(coords)
        if np.max(np.abs(g)) < 1e-6:
            break
        if hess is None or step % 4 == 0:
            hess = h_exact
        else:
            hess = ops.bofill_update(hess, coords - prev_c, g - prev_g)
        dx, diag = ops.prfo_step(coords, g, hess, max_step_bohr=0.2)
        prev_c, prev_g = coords.copy(), g.copy()
        coords = coords + dx
    g_final, _ = fd_grad_hess(coords)
    assert float(np.max(np.abs(g_final))) < 1e-5
    assert abs(np.linalg.norm(coords[1] - coords[0]) - 2.0) < 1e-4
    assert abs(np.linalg.norm(coords[2] - coords[1]) - 2.0) < 1e-4

    # Conformer deduplication (Kabsch-aligned) & Boltzmann ensemble free energy
    a = [("C", 0.0, 0.0, 0.0), ("O", 1.4, 0.0, 0.0), ("H", 1.8, 0.9, 0.0)]
    # Rotated 90 deg around z -> identical conformer
    a_rot = [("C", 0.0, 0.0, 0.0), ("O", 0.0, 1.4, 0.0), ("H", -0.9, 1.8, 0.0)]
    b = [("C", 0.0, 0.0, 0.0), ("O", 1.4, 0.0, 0.0), ("H", 0.4, -0.9, 0.5)]
    ens_path = tmp_path / "ens.xyz"
    ops.write_xyz_ensemble(ens_path, [("c0", a), ("c1_rot", a_rot), ("c2_diff", b)])
    frames = ops.read_xyz_ensemble(ens_path)
    assert len(frames) == 3
    unique = ops.deduplicate_conformers(frames, rmsd_threshold=0.25)
    assert [u[0] for u in unique] == [0, 2]

    ens = ops.compute_boltzmann_ensemble(
        [
            {"conformer_id": "conf_000", "converged": True, "imaginary_frequency_count": 0, "energy_hartree": -10.0, "free_energy_hartree": -10.000},
            {"conformer_id": "conf_001", "converged": True, "imaginary_frequency_count": 0, "energy_hartree": -9.999, "free_energy_hartree": -9.999},
            {"conformer_id": "conf_bad", "converged": True, "imaginary_frequency_count": 1, "energy_hartree": -10.5, "free_energy_hartree": -10.5},
        ],
        temperature_k=298.15,
    )
    assert ens["n_valid_minima"] == 2
    assert ens["lowest_conformer_id"] == "conf_000"
    valid_rows = [c for c in ens["conformers"] if c.get("boltzmann_weight") is not None]
    assert abs(sum(c["boltzmann_weight"] for c in valid_rows) - 1.0) < 1e-12
    assert ens["ensemble_free_energy_hartree"] < ens["lowest_free_energy_hartree"]


def test_xtb_ts_opt_verify_and_conformer_screen_closed_loop(tmp_path: Path):
    xtb_dir = ROOT / "packs/chemical/scripts/xtb"
    fake_xtb = tmp_path / "fake_xtb.py"
    fake_xtb.write_text(
        """#!/usr/bin/env python3
import math, sys
from pathlib import Path

args = sys.argv[1:]
xyz_lines = Path(args[0]).read_text().splitlines()
n = int(xyz_lines[0].strip())
atoms = []
for line in xyz_lines[2:2+n]:
    p = line.split()
    atoms.append((p[0], float(p[1]), float(p[2]), float(p[3])))
BOHR = 0.529177210903
r_bohr = (atoms[1][3] - atoms[0][3]) / BOHR
r0 = 2.0
# Quadratic saddle along z (negative curvature k = -0.2) centered at r_bohr = 2.0
e_val = -1.0 - 0.1 * (r_bohr - r0) ** 2
g_z = -0.2 * (r_bohr - r0)

if "--grad" in args:
    Path("gradient").write_text(
        "$grad\\n"
        f"  cycle = 1  SCF energy = {e_val:.12f}  |dE/dxyz| = {abs(g_z):.8f}\\n"
        f"  0.0 0.0 {atoms[0][3]/BOHR:.12f} H\\n"
        f"  0.0 0.0 {atoms[1][3]/BOHR:.12f} H\\n"
        f"  0.0 0.0 {-g_z:.12E}\\n"
        f"  0.0 0.0 {g_z:.12E}\\n"
        "$end\\n"
    )
    print(f"* xtb version 6.7.1\\nHamiltonian GFN2-xTB\\nconvergence criteria satisfied after 3 iterations\\n:: total energy {e_val:.12f} Eh\\n* finished run on 2026\\nnormal termination of xtb\\n")
elif "--hess" in args:
    # 6x6 Hessian with negative curvature along z-stretch
    h = [[0.0]*6 for _ in range(6)]
    h[2][2] = -0.2; h[5][5] = -0.2; h[2][5] = 0.2; h[5][2] = 0.2
    lines = ["$hessian"]
    for row in h:
        lines.append(" ".join(f"{v:14.10f}" for v in row))
    Path("hessian").write_text("\\n".join(lines) + "\\n")
    Path("vibspectrum").write_text("$vibrational spectrum\\n 1 a -500.00 1.0\\n$end\\n")
    Path("g98.out").write_text(
        " Frequencies --  -500.00\\n Atom AN X Y Z\\n 1 1 0.00 0.00 -0.70\\n 2 1 0.00 0.00 0.70\\n"
    )
    print(f"* xtb version 6.7.1\\nHamiltonian GFN2-xTB\\nconvergence criteria satisfied after 3 iterations\\n:: total energy {e_val:.12f} Eh\\n:: total free energy {e_val + 0.01:.12f} Eh\\nimaginary freq.: -500.00 cm^-1\\n* finished run on 2026\\nnormal termination of xtb\\n")
elif "--ohess" in args:
    cwd = str(Path.cwd())
    if "endpoint_plus" in cwd or "conf_000" in cwd:
        e_opt, g_opt, z2 = -1.03, -1.02, 1.35
    else:
        e_opt, g_opt, z2 = -1.04, -1.03, 0.75
    Path("xtbopt.xyz").write_text(f"2\\nopt\\nH 0.0 0.0 0.0\\nH 0.0 0.0 {z2:.6f}\\n")
    Path(".xtboptok").write_text("ok\\n")
    Path("hessian").write_text("$hessian\\n0.0\\n")
    Path("vibspectrum").write_text("$vibrational spectrum\\n 1 a 420.00 1.0\\n$end\\n")
    Path("g98.out").write_text(" Frequencies -- 420.00\\n Atom AN X Y Z\\n 1 1 0 0 -0.7\\n 2 1 0 0 0.7\\n")
    print(f"* xtb version 6.7.1\\nHamiltonian GFN2-xTB\\nconvergence criteria satisfied after 3 iterations\\n*** GEOMETRY OPTIMIZATION CONVERGED AFTER 3 ITERATIONS ***\\n:: total energy {e_opt:.12f} Eh\\n:: total free energy {g_opt:.12f} Eh\\n* finished run on 2026\\nnormal termination of xtb\\n")
""",
        encoding="utf-8",
    )
    fake_xtb.chmod(0o755)

    # 1. ts-opt-verify: starts off-saddle (r = 2.08 bohr), converges to r = 2.00 bohr, verifies endpoints
    seed = tmp_path / "seed_ts.xyz"
    seed.write_text("2\nseed\nH 0.0 0.0 0.0\nH 0.0 0.0 1.1006886\n", encoding="utf-8")
    out_ts = tmp_path / "out_ts_opt"
    proc = subprocess.run(
        [sys.executable, str(xtb_dir / "run.py"), "--xyz", str(seed), "--task", "ts-opt-verify",
         "--executable", str(fake_xtb), "--output-dir", str(out_ts), "--grad-tol", "1e-4"],
        env={**os.environ, "CORAGENT_JOB_CPUS": "2"},
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    res = json.loads((out_ts / "result.json").read_text())
    assert res["ts_optimization"]["converged"] is True
    assert res["ts_diagnostics"]["has_one_imaginary_mode"] is True
    assert res["ts_diagnostics"]["geometrically_distinct_endpoints"] is True
    assert (out_ts / "ts_opt.xyz").is_file()
    assert (out_ts / "endpoint_plus.xyz").is_file()
    assert (out_ts / "endpoint_minus.xyz").is_file()

    # 2. conformer-screen: 3 input frames (frame 1 duplicate of frame 0, frame 2 distinct)
    ens = tmp_path / "ensemble.xyz"
    ens.write_text(
        "2\nc0\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n"
        "2\nc1_dup\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n"
        "2\nc2_long\nH 0.0 0.0 0.0\nH 0.0 0.0 1.80\n",
        encoding="utf-8",
    )
    out_conf = tmp_path / "out_conf"
    proc2 = subprocess.run(
        [sys.executable, str(xtb_dir / "run.py"), "--xyz", str(ens), "--task", "conformer-screen",
         "--executable", str(fake_xtb), "--output-dir", str(out_conf), "--rmsd-threshold", "0.2"],
        env={**os.environ, "CORAGENT_JOB_CPUS": "2"},
        capture_output=True, text=True, check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    res2 = json.loads((out_conf / "result.json").read_text())
    ce = res2["conformer_ensemble"]
    assert ce["n_input_frames"] == 3
    assert ce["n_after_dedup"] == 2
    assert ce["n_valid_minima"] == 2
    assert (out_conf / "conformers.xyz").is_file()
    assert ce["coverage"]["complete_for_input"] is True
    assert ce["coverage"]["deferred_input_indices"] == []
    limited = tmp_path / "limited"
    subprocess.run([sys.executable, str(xtb_dir / "run.py"), "--xyz", str(ens), "--task", "conformer-screen",
                    "--executable", str(fake_xtb), "--output-dir", str(limited), "--rmsd-threshold", "0.2",
                    "--max-conformers", "1"], capture_output=True, text=True, check=True)
    budgeted = json.loads((limited / "result.json").read_text())["conformer_ensemble"]
    assert budgeted["n_after_dedup"] == 2
    assert budgeted["coverage"] == {
        "scope": "provided input ensemble, not exhaustive chemical sampling", "evaluation_budget": 1,
        "evaluated": 1, "deferred_input_indices": [2], "complete_for_input": False,
        "termination_reason": "evaluation_budget",
    }


@pytest.mark.parametrize('policy,complete,success', [
    ('strict', True, True), ('strict', False, False),
    ('endpoint_relaxation', False, True), ('mode_displacement', False, True),
])
def test_gaussian_opt_freq_refine_and_ts_irc_verify_closed_loop(tmp_path: Path, monkeypatch, policy, complete, success):
    monkeypatch.setenv('FIXTURE_IRC_COMPLETE', str(int(complete)))
    g_dir = ROOT / "packs/chemical/scripts/gaussian"
    fake_g16 = tmp_path / "fake_g16.py"
    fake_g16.write_text(
        """#!/usr/bin/env python3
import sys, os
from pathlib import Path

gjf = sys.stdin.read()
route = next((ln.strip() for ln in gjf.splitlines() if ln.strip().startswith("#")), "#p HF/STO-3G SP")
cwd = Path.cwd().name

def geom_block(z2):
    return (
        "                         Standard orientation:\\n"
        " ---------------------------------------------------------------------\\n"
        " Center     Atomic      Atomic             Coordinates (Angstroms)\\n"
        " Number     Number       Type             X           Y           Z\\n"
        " ---------------------------------------------------------------------\\n"
        "      1          1           0        0.000000    0.000000    0.000000\\n"
        f"      2          1           0        0.000000    0.000000    {z2:.6f}\\n"
        " ---------------------------------------------------------------------\\n"
    )

def freq_block(f1):
    return (
        " Harmonic frequencies (cm**-1), IR intensities (KM/Mole), Raman scattering\\n"
        "                      1\\n"
        "                      A\\n"
        f" Frequencies --   {f1:8.4f}\\n"
        " Red. masses --     1.0000\\n"
        "  Atom  AN      X      Y      Z\\n"
        "     1   1     0.00   0.00  -0.70\\n"
        "     2   1     0.00   0.00   0.70\\n"
    )

if "IRC=(" in route:
    direction = "FORWARD" if "Forward" in route else "REVERSE"
    z_mid = 1.25 if direction == "FORWARD" else 0.88
    z_end = 1.45 if direction == "FORWARD" else 0.72
    print(f" --------------------------------------------------\\n {route}\\n --------------------------------------------------")
    print(geom_block(1.05))
    print(f" SCF Done:  E(RHF) =  -1.095000000     A.U.")
    print(f" Point Number 1 in {direction} path direction")
    print(f" Point Number:   1          Path Number:   1")
    print(" CURRENT STRUCTURE (Angstroms)\\n"
          "     1     1   0.000000   0.000000   0.000000\\n"
          f"     2     1   0.000000   0.000000   {z_mid:.6f}")
    print(f" NET REACTION COORDINATE UP TO THIS POINT =    0.12000")
    print(f" SCF Done:  E(RHF) =  -1.120000000     A.U.")
    print(f" Point Number:   2          Path Number:   1")
    print(" CURRENT STRUCTURE (Angstroms)\\n"
          "     1     1   0.000000   0.000000   0.000000\\n"
          f"     2     1   0.000000   0.000000   {z_end:.6f}")
    print(f" NET REACTION COORDINATE UP TO THIS POINT =    0.25000")
    if os.environ["FIXTURE_IRC_COMPLETE"] == "1": print(f" Calculation of {direction} path complete.")
    print(" Normal termination of Gaussian 16.")
else:
    if cwd == "opt_freq_0":
        e_val, g_val, f1, z2 = -1.100, -1.090, -150.0, 1.00
    elif cwd == "ts_opt_freq":
        e_val, g_val, f1, z2 = -1.080, -1.070, -600.0, 1.05
    elif cwd == "endpoint_plus":
        e_val, g_val, f1, z2 = -1.120, -1.110, 400.0, 1.45
    else:
        e_val, g_val, f1, z2 = -1.130, -1.120, 420.0, 0.72
    print(f" --------------------------------------------------\\n {route}\\n --------------------------------------------------")
    print(geom_block(z2))
    print(f" SCF Done:  E(RHF) =  {e_val:.10f}     A.U. after    5 cycles")
    print("         Item               Value     Threshold  Converged?\\n"
          " Maximum Force            0.000001     0.000015     YES\\n"
          " RMS     Force            0.000001     0.000010     YES\\n"
          " Maximum Displacement     0.000001     0.000060     YES\\n"
          " RMS     Displacement     0.000001     0.000040     YES\\n"
          " Optimization completed.\\n    -- Stationary point found.")
    print(freq_block(f1))
    print(f" Sum of electronic and thermal Free Energies=      {g_val:.6f}")
    print(" Normal termination of Gaussian 16.")
""",
        encoding="utf-8",
    )
    fake_g16.chmod(0o755)

    seed = tmp_path / "h2.xyz"
    seed.write_text("2\nh2\nH 0.0 0.0 0.0\nH 0.0 0.0 1.0\n", encoding="utf-8")

    # 1. opt-freq-refine
    out_ref = tmp_path / "g_ref"
    p1 = subprocess.run(
        [sys.executable, str(g_dir / "run.py"), "--xyz", str(seed), "--task", "opt-freq-refine",
         "--method", "HF", "--basis", "STO-3G", "--executable", str(fake_g16), "--output-dir", str(out_ref)],
        capture_output=True, text=True, check=False,
    )
    assert p1.returncode == 0, p1.stderr
    r1 = json.loads((out_ref / "result.json").read_text())
    expected = "sha256:" + hashlib.sha256(seed.read_bytes()).hexdigest()
    assert r1["input_sha256"] == r1["steps"][0]["input_sha256"] == expected
    assert r1["refinement"]["attempts"] == 1
    assert r1["refinement"]["eliminated"] is True

    # 2. ts-irc-verify
    out_ts = tmp_path / "g_ts"
    p2 = subprocess.run(
        [sys.executable, str(g_dir / "run.py"), "--xyz", str(seed), "--task", "ts-irc-verify", "--endpoint-policy", policy,
         "--method", "HF", "--basis", "STO-3G", "--executable", str(fake_g16), "--output-dir", str(out_ts)],
        capture_output=True, text=True, check=False,
    )
    if not success:
        assert p2.returncode != 0
        assert not (out_ts / 'endpoint_plus.xyz').exists()
        assert not (out_ts / 'ts_plus_seed.xyz').exists()
        return
    assert p2.returncode == 0, p2.stderr
    r2 = json.loads((out_ts / "result.json").read_text())
    ver = r2["ts_diagnostics"]
    assert ver["has_one_imaginary_mode"] is True
    assert ver["endpoint_source"] == policy
    assert ver["geometrically_distinct_endpoints"] is True
    assert abs(ver["endpoint_plus"]["delta_e_barrier_kcal"] - 0.04 * 627.5094740631) < 1e-3
    assert abs(ver["endpoint_minus"]["delta_e_barrier_kcal"] - 0.05 * 627.5094740631) < 1e-3
    assert (out_ts / "ts_opt.xyz").is_file()
    if policy != "mode_displacement":
        assert "IRC=(Forward,LQA,CalcFC," in (out_ts / "irc_forward" / "input.gjf").read_text()
    assert (out_ts / "endpoint_plus.xyz").is_file()
    assert (out_ts / "endpoint_minus.xyz").is_file()


def test_cf22d_opt_freq_refine_and_ts_verify_closed_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cf_dir = ROOT / "packs/chemical/scripts/cf22d"
    monkeypatch.syspath_prepend(str(cf_dir))
    monkeypatch.syspath_prepend(str(SHARED_DIR))
    # These entrypoints use local module names in separate production processes.
    # Bind those names explicitly in this in-process test, then restore them so
    # another engine's cli/runner imports cannot depend on pytest shard order.
    for name in ("cli", "runner"):
        spec = importlib.util.spec_from_file_location(name, cf_dir / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
    run_mod = _load_module("cf22d_run_test", cf_dir / "run.py")

    def fake_run_pyscf(config):
        name = config.output_dir.name
        if name == "opt_freq_0":
            e, g, imag, z2 = -1.10, -1.09, [-140.0], 1.00
        elif name == "ts_freq":
            e, g, imag, z2 = -1.08, -1.07, [-550.0], 1.05
        elif name == "endpoint_plus":
            e, g, imag, z2 = -1.12, -1.11, [], 1.45
        else:
            e, g, imag, z2 = -1.13, -1.12, [], 0.72
        (config.output_dir / "pyscf_geometry.xyz").write_text(f"2\nopt\nH 0.0 0.0 0.0\nH 0.0 0.0 {z2:.6f}\n", encoding="utf-8")
        if imag:
            (config.output_dir / "pyscf_modes.json").write_text(
                json.dumps({"schema_version": "pyscf-modes/1", "modes": [{"frequency_cm-1": imag[0], "displacements": [[0.0, 0.0, -0.7], [0.0, 0.0, 0.7]]}]}),
                encoding="utf-8",
            )
        return {
            "execution_completed": True,
            "pyscf_version": "2.14.0-fixture",
            "summary": {
                "scf_converged": True,
                "optimization_converged": True,
                "electronic_energy_hartree": e,
                "gibbs_hartree": g,
                "imaginary_frequency_count": len(imag),
                "imaginary_frequencies_cm-1": imag,
            },
        }

    monkeypatch.setattr(run_mod, "run_pyscf", fake_run_pyscf)
    seed = tmp_path / "h2.xyz"
    seed.write_text("2\nh2\nH 0.0 0.0 0.0\nH 0.0 0.0 1.0\n", encoding="utf-8")

    out_ref = tmp_path / "cf_ref"
    rc1 = run_mod.main(["--xyz", str(seed), "--task", "opt_freq_refine", "--output-dir", str(out_ref), "--basis", "sto-3g"])
    assert rc1 == 0
    r1 = json.loads((out_ref / "result.json").read_text())
    expected = "sha256:" + hashlib.sha256(seed.read_bytes()).hexdigest()
    assert r1["input_sha256"] == r1["steps"][0]["input_sha256"] == expected
    assert r1["refinement"]["attempts"] == 1
    assert r1["refinement"]["eliminated"] is True

    out_ts = tmp_path / "cf_ts"
    rc2 = run_mod.main(["--xyz", str(seed), "--task", "ts_verify", "--output-dir", str(out_ts), "--basis", "sto-3g"])
    assert rc2 == 0
    r2 = json.loads((out_ts / "result.json").read_text())
    ver = r2["ts_diagnostics"]
    assert ver["has_one_imaginary_mode"] is True
    assert ver["geometrically_distinct_endpoints"] is True
    assert abs(ver["endpoint_plus"]["delta_e_barrier_kcal"] - 0.04 * 627.5094740631) < 1e-3
    assert abs(ver["endpoint_minus"]["delta_e_barrier_kcal"] - 0.05 * 627.5094740631) < 1e-3
    assert (out_ts / "ts_opt.xyz").is_file()
    assert (out_ts / "endpoint_plus.xyz").is_file()
    assert (out_ts / "endpoint_minus.xyz").is_file()
