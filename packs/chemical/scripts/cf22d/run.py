"""Command-line entrypoint for the bound PySCF/CF22D runtime."""

from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_shared"))
from science import prepare, digest, finite_energy, finish, read_xyz
from geometry_safety import assess, require_safe
from workflow_ops import build_ts_diagnostics, displace_geometry, write_xyz

from runner import build_config, run_pyscf
from cli import build_parser, parse_arguments


def _run_pyscf_step(
    args,
    step_dir: Path,
    geometry: Path,
    task: str,
    expected_elements: list[str],
    *,
    safety_profile: str = "general",
    allow_any_xc: bool = False,
):
    engine_label = "PySCF" if allow_any_xc else "CF22D"
    current_atoms = read_xyz(geometry)
    safety = assess([atom[0] for atom in current_atoms], [atom[1:] for atom in current_atoms], profile=safety_profile)
    require_safe(safety)
    args.task = task
    config = replace(build_config(args, allow_any_xc=allow_any_xc), xyz=geometry, output_dir=step_dir, keep_scratch=False)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    # PySCF's scientific log remains distinct from Job stdout/stderr.
    with (config.output_dir / "pyscf.out").open("w") as log:
        with redirect_stdout(log):
            value = run_pyscf(config)
    summary = value["summary"]
    if not value["execution_completed"] or summary["scf_converged"] is not True:
        raise ValueError(f"{engine_label} did not complete with converged SCF")
    if task in {"opt", "opt_freq", "ts", "ts_freq"}:
        if summary["optimization_converged"] is not True:
            raise ValueError(f"{engine_label} optimization did not converge")
        next_geometry = config.output_dir / "pyscf_geometry.xyz"
        if [atom[0] for atom in read_xyz(next_geometry)] != expected_elements:
            raise ValueError("optimized geometry atom order changed")
    else:
        next_geometry = geometry
    step_record = {
        "task": task,
        "step_dir": step_dir.name,
        "input_sha256": digest(geometry),
        "energy_hartree": finite_energy(summary["electronic_energy_hartree"]),
        "free_energy_hartree": summary.get("gibbs_hartree") if summary.get("thermochemistry_complete") is True else None,
        "geometry_sha256": digest(next_geometry),
        "geometry_safety": safety,
        "summary": summary,
        "program_version": value["pyscf_version"],
    }
    return step_record, next_geometry


def _lowest_imag_mode(step_dir: Path):
    modes_path = step_dir / "pyscf_modes.json"
    if not modes_path.is_file():
        return None
    payload = json.loads(modes_path.read_text(encoding="utf-8"))
    modes = payload.get("modes") or []
    imag = [m for m in modes if float(m["frequency_cm-1"]) < 0.0]
    if not imag:
        return None
    lowest = min(imag, key=lambda m: float(m["frequency_cm-1"]))
    vec = [(float(dx), float(dy), float(dz)) for dx, dy, dz in lowest["displacements"]]
    return float(lowest["frequency_cm-1"]), vec


def run_workflow(argv: list[str] | None = None, *, allow_any_xc: bool = False, entrypoint: str | None = None) -> int:
    args = parse_arguments(argv, allow_any_xc=allow_any_xc)
    engine_label = "PySCF" if allow_any_xc else "CF22D"
    method_label = args.xc if allow_any_xc else "CF22D"
    script_file = entrypoint or __file__
    out = None
    result = None
    try:
        out, atoms, result = prepare(args, method_label, args.basis)
        expected_elements = [atom[0] for atom in atoms]
        original_task = args.task
        geometry = out / "input.xyz"

        if original_task in {"sp", "opt", "ts", "freq", "thermo", "opt_freq", "ts_freq", "opt-sp"}:
            for task in (["opt", "sp"] if original_task == "opt-sp" else [original_task]):
                rec, geometry = _run_pyscf_step(
                    args, out / task, geometry, task, expected_elements, allow_any_xc=allow_any_xc
                )
                result["steps"].append(rec)

        elif original_task == "opt_freq_refine":
            cur_dir = out / "opt_freq_0"
            rec, geometry = _run_pyscf_step(
                args, cur_dir, geometry, "opt_freq", expected_elements, allow_any_xc=allow_any_xc
            )
            result["steps"].append(rec)
            initial_imag = list(rec["summary"].get("imaginary_frequencies_cm-1") or [])
            attempts = 0
            while (rec["summary"].get("imaginary_frequency_count") or 0) > 0 and attempts < args.max_refine:
                mode_info = _lowest_imag_mode(cur_dir)
                if mode_info is None:
                    raise RuntimeError(
                        f"{engine_label} reported imaginary frequencies but pyscf_modes.json normal modes could not be parsed"
                    )
                attempts += 1
                lowest_freq, vec = mode_info
                sign = 1.0 if attempts % 2 == 1 else -1.0
                disp_path = out / f"displaced_{attempts}.xyz"
                write_xyz(
                    disp_path,
                    displace_geometry(read_xyz(geometry), vec, args.disp_step, sign=sign),
                    f"displaced {lowest_freq:.2f} cm-1 sign={sign:+.0f}",
                )
                cur_dir = out / f"opt_freq_refine_{attempts}"
                rec, geometry = _run_pyscf_step(
                    args, cur_dir, disp_path, "opt_freq", expected_elements, allow_any_xc=allow_any_xc
                )
                result["steps"].append(rec)
            final_imag = list(rec["summary"].get("imaginary_frequencies_cm-1") or [])
            result["refinement"] = {
                "attempts": attempts,
                "eliminated": len(final_imag) == 0,
                "outcome_status": "no_imaginary_modes" if len(final_imag) == 0 else "uneliminated_imaginary_mode",
                "initial_imaginary_cm-1": initial_imag,
                "final_imaginary_cm-1": final_imag,
            }

        elif original_task == "ts_verify":
            ts_dir = out / "ts_freq"
            ts_rec, ts_geom = _run_pyscf_step(
                args,
                ts_dir,
                geometry,
                "ts_freq",
                expected_elements,
                safety_profile="ts_candidate",
                allow_any_xc=allow_any_xc,
            )
            result["steps"].append(ts_rec)
            shutil.copyfile(ts_geom, out / "ts_opt.xyz")
            geometry = ts_geom
            imag = list(ts_rec["summary"].get("imaginary_frequencies_cm-1") or [])
            if len(imag) != 1:
                result["ts_diagnostics"] = build_ts_diagnostics(
                    ts_energy=ts_rec["energy_hartree"],
                    ts_free_energy=ts_rec["free_energy_hartree"],
                    imag_freqs=imag,
                    endpoint_source="mode_displacement",
                    extra={"outcome_status": "not_single_imaginary_mode"},
                )
            else:
                mode_info = _lowest_imag_mode(ts_dir)
                if mode_info is None:
                    raise RuntimeError(
                        f"{engine_label} reported a single TS imaginary mode but pyscf_modes.json normal modes could not be parsed"
                    )
                ts_freq, vec = mode_info
                ts_atoms = read_xyz(ts_geom)
                plus_seed = out / "ts_plus_seed.xyz"
                minus_seed = out / "ts_minus_seed.xyz"
                write_xyz(plus_seed, displace_geometry(ts_atoms, vec, args.disp_step, sign=+1.0), f"TS +disp ({ts_freq:.2f} cm-1)")
                write_xyz(minus_seed, displace_geometry(ts_atoms, vec, args.disp_step, sign=-1.0), f"TS -disp ({ts_freq:.2f} cm-1)")
                plus_rec, plus_geom = _run_pyscf_step(
                    args, out / "endpoint_plus", plus_seed, "opt_freq", expected_elements, allow_any_xc=allow_any_xc
                )
                minus_rec, minus_geom = _run_pyscf_step(
                    args, out / "endpoint_minus", minus_seed, "opt_freq", expected_elements, allow_any_xc=allow_any_xc
                )
                result["steps"].extend([plus_rec, minus_rec])
                shutil.copyfile(plus_geom, out / "endpoint_plus.xyz")
                shutil.copyfile(minus_geom, out / "endpoint_minus.xyz")
                result["ts_diagnostics"] = build_ts_diagnostics(
                    ts_energy=ts_rec["energy_hartree"],
                    ts_free_energy=ts_rec["free_energy_hartree"],
                    imag_freqs=imag,
                    plus_energy=plus_rec["energy_hartree"],
                    plus_free_energy=plus_rec["free_energy_hartree"],
                    plus_imag_count=plus_rec["summary"].get("imaginary_frequency_count"),
                    minus_energy=minus_rec["energy_hartree"],
                    minus_free_energy=minus_rec["free_energy_hartree"],
                    minus_imag_count=minus_rec["summary"].get("imaginary_frequency_count"),
                    plus_atoms=read_xyz(plus_geom),
                    minus_atoms=read_xyz(minus_geom),
                    endpoint_source="mode_displacement",
                )

        shutil.copyfile(geometry, out / "geometry.xyz")
        finish(out, result, script_file)
        return 0
    except Exception as exc:
        if out is not None and result is not None:
            finish(out, result, script_file, exc)
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    return run_workflow(argv, allow_any_xc=False, entrypoint=__file__)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["build_parser", "main", "run_workflow"]
