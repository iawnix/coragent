"""Run and validate GFN2-xTB SP, opt, Hessian, refinement, TS opt/verify, and conformer screening."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
from science import prepare, new_result, read_xyz, digest, finite_energy, finish, write_json
from xyz import validate_electronic_state
from geometry_safety import assess, require_safe
from workflow_ops import (
    BOHR_TO_ANGSTROM,
    bofill_update,
    build_ts_diagnostics,
    compute_boltzmann_ensemble,
    deduplicate_conformers,
    displace_geometry,
    prfo_step,
    read_xyz_ensemble,
    rmsd_atoms,
    write_xyz,
    write_xyz_ensemble,
)
from parser import parse_xtb_artifacts
from cli import parse_arguments


def validate(summary, parser_task, *, expected_charge=None, expected_uhf=None):
    if str(summary.get('method', '')).upper().replace('-', '') != 'GFN2XTB':
        raise ValueError('output does not identify GFN2-xTB')
    if not summary['execution_completed'] or not summary['scc_converged'] or summary['missing_artifacts']:
        raise ValueError('xTB did not terminate with converged SCC and required outputs')
    if expected_charge is not None and summary.get('charge') is not None and summary['charge'] != expected_charge:
        raise ValueError(f"xTB net charge mismatch: expected {expected_charge}, got {summary['charge']}")
    if expected_uhf is not None and summary.get('unpaired_electrons') is not None and summary['unpaired_electrons'] != expected_uhf:
        raise ValueError(f"xTB unpaired electrons mismatch: expected {expected_uhf}, got {summary['unpaired_electrons']}")
    if parser_task in {'opt', 'opt_freq'} and not summary['optimization_converged']:
        raise ValueError('xTB optimization did not converge')
    return finite_energy(summary['total_energy_hartree'])


def parse_g98_modes(g98_path: Path, atom_count: int) -> list[tuple[float, list[tuple[float, float, float]]]]:
    """Parse Gaussian-98 style normal modes written by xtb --hess/--ohess."""
    if not g98_path.is_file():
        return []
    lines = g98_path.read_text(encoding='utf-8', errors='replace').splitlines()
    modes: list[tuple[float, list[tuple[float, float, float]]]] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if 'Frequencies --' in line:
            freqs = [float(tok) for tok in line.split('Frequencies --', 1)[1].split()]
            idx += 1
            while idx < len(lines) and not re.match(r'^\s*Atom\s+AN\b', lines[idx]):
                idx += 1
            if idx >= len(lines):
                break
            idx += 1
            block_vecs: list[list[tuple[float, float, float]]] = [[] for _ in freqs]
            for _ in range(atom_count):
                if idx >= len(lines):
                    break
                parts = lines[idx].split()
                idx += 1
                if len(parts) < 2 + 3 * len(freqs):
                    continue
                for col in range(len(freqs)):
                    base = 2 + 3 * col
                    block_vecs[col].append((float(parts[base]), float(parts[base + 1]), float(parts[base + 2])))
            for freq, vec in zip(freqs, block_vecs):
                if len(vec) == atom_count:
                    modes.append((freq, vec))
        else:
            idx += 1
    return modes


def parse_xtb_gradient(grad_path: Path, atom_count: int):
    """Parse Turbomole-format xTB gradient file into (N, 3) float array in Eh/bohr."""
    import numpy as np

    lines = [ln.strip() for ln in grad_path.read_text(encoding='utf-8').splitlines() if ln.strip()]
    if len(lines) < 2 * atom_count + 3 or lines[0] != '$grad':
        raise ValueError('malformed xTB gradient file')
    grad_lines = lines[2 + atom_count : 2 + 2 * atom_count]
    rows = []
    for ln in grad_lines:
        parts = ln.split()
        if len(parts) < 3:
            raise ValueError('malformed gradient row')
        rows.append([float(tok.replace('D', 'E').replace('d', 'e')) for tok in parts[:3]])
    return np.array(rows, dtype=float)


def parse_xtb_hessian(hess_path: Path, atom_count: int):
    """Parse Turbomole-format xTB hessian file into (3N, 3N) float array in Eh/bohr^2."""
    import numpy as np

    dim = 3 * atom_count
    values: list[float] = []
    for ln in hess_path.read_text(encoding='utf-8').splitlines():
        s = ln.strip()
        if not s or s.startswith('$'):
            continue
        for tok in s.split():
            values.append(float(tok.replace('D', 'E').replace('d', 'e')))
    if len(values) != dim * dim:
        raise ValueError(f'expected {dim * dim} Hessian entries, found {len(values)}')
    return np.array(values, dtype=float).reshape((dim, dim))


def run_xtb_step(
    step_dir: Path,
    geometry: Path,
    mode: str,
    args,
    executable: str,
    expected_elements: list[str],
    parallel_cpus: int | None = None,
    *,
    safety_profile: str = 'general',
) -> tuple[dict, Path]:
    step_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(geometry, step_dir / 'input.xyz')
    current_atoms = read_xyz(step_dir / 'input.xyz')
    safety = assess([atom[0] for atom in current_atoms], [atom[1:] for atom in current_atoms], profile=safety_profile)
    require_safe(safety)
    command = [executable, 'input.xyz', '--gfn', '2', '--chrg', str(args.charge), '--uhf', str(args.multiplicity - 1)]
    if args.solvent:
        command += ['--alpb', args.solvent]
    if abs(getattr(args, 'temperature', 298.15) - 298.15) > 1e-6 and mode in {'hess', 'ohess'}:
        xcontrol = step_dir / 'xcontrol'
        xcontrol.write_text(f"$thermo\n   temp={args.temperature:.4f}\n$end\n", encoding='utf-8')
        command += ['--input', 'xcontrol']
    cpus = parallel_cpus if parallel_cpus is not None else (int(os.environ['CORAGENT_JOB_CPUS']) if os.environ.get('CORAGENT_JOB_CPUS') else None)
    if cpus and cpus > 0:
        command += ['--parallel', str(cpus)]
    if mode == 'opt':
        command += ['--opt', args.opt_level]
        parser_task = 'opt'
    elif mode == 'sp':
        command += ['--sp']
        parser_task = 'sp'
    elif mode == 'grad':
        command += ['--grad']
        parser_task = 'sp'
    elif mode == 'hess':
        command += ['--hess']
        parser_task = 'freq'
    elif mode == 'ohess':
        command += ['--ohess', args.opt_level]
        parser_task = 'opt_freq'
    else:
        raise ValueError(f'unsupported xTB mode: {mode}')

    write_json(step_dir / 'command.json', command)
    with (step_dir / 'xtb.out').open('w') as log:
        run = subprocess.run(command, cwd=step_dir, stdout=log, stderr=subprocess.STDOUT)
    if run.returncode:
        raise RuntimeError(f'xTB {mode} exited {run.returncode}')
    parsed = parse_xtb_artifacts(parser_task, {p.name: p for p in step_dir.iterdir() if p.is_file()})
    write_json(step_dir / 'parsed.json', parsed)
    energy = validate(
        parsed['summary'],
        parser_task,
        expected_charge=args.charge,
        expected_uhf=args.multiplicity - 1,
    )
    out_geom = step_dir / 'xtbopt.xyz' if parser_task in {'opt', 'opt_freq'} else step_dir / 'input.xyz'
    if parser_task in {'opt', 'opt_freq'}:
        if [x[0] for x in read_xyz(out_geom)] != expected_elements:
            raise ValueError('optimized geometry atom order changed')
    step_record = {
        'task': mode,
        'step_dir': step_dir.name,
        'input_sha256': digest(step_dir / 'input.xyz'),
        'energy_hartree': energy,
        'free_energy_hartree': parsed['summary'].get('total_free_energy_hartree'),
        'geometry_sha256': digest(out_geom),
        'geometry_safety': safety,
        'summary': parsed['summary'],
    }
    return step_record, out_geom


def _run_ohess_refine(base_dir: Path, seed_geom: Path, args, executable: str, expected_elements: list[str], parallel_cpus: int | None = None):
    steps = []
    cur_step_dir = base_dir / 'ohess_0'
    rec, geometry = run_xtb_step(cur_step_dir, seed_geom, 'ohess', args, executable, expected_elements, parallel_cpus)
    steps.append(rec)
    initial_imag = list(rec['summary'].get('imaginary_frequencies_cm-1') or [])
    attempts = 0
    while (rec['summary'].get('imaginary_frequency_count') or 0) > 0 and attempts < args.max_refine:
        modes = parse_g98_modes(cur_step_dir / 'g98.out', len(expected_elements))
        imag_modes = [m for m in modes if m[0] < 0.0]
        if not imag_modes:
            raise RuntimeError('xTB reported imaginary frequencies but g98.out normal modes could not be parsed')
        attempts += 1
        lowest_freq, vec = min(imag_modes, key=lambda item: item[0])
        cur_atoms = read_xyz(geometry)
        sign = 1.0 if attempts % 2 == 1 else -1.0
        displaced = displace_geometry(cur_atoms, vec, args.disp_step, sign=sign)
        disp_path = base_dir / f'displaced_{attempts}.xyz'
        write_xyz(disp_path, displaced, f'displaced along {lowest_freq:.2f} cm-1 sign={sign:+.0f}')
        cur_step_dir = base_dir / f'ohess_refine_{attempts}'
        rec, geometry = run_xtb_step(cur_step_dir, disp_path, 'ohess', args, executable, expected_elements, parallel_cpus)
        steps.append(rec)
    final_imag = list(rec['summary'].get('imaginary_frequencies_cm-1') or [])
    refinement = {
        'attempts': attempts,
        'eliminated': len(final_imag) == 0,
        'outcome_status': 'no_imaginary_modes' if len(final_imag) == 0 else 'uneliminated_imaginary_mode',
        'initial_imaginary_cm-1': initial_imag,
        'final_imaginary_cm-1': final_imag,
    }
    return steps, rec, geometry, refinement


def _run_ts_verify_from_geometry(out: Path, geometry: Path, args, executable: str, expected_elements: list[str], *, ts_dir_name: str = 'ts_hess'):
    steps = []
    ts_dir = out / ts_dir_name
    ts_rec, geometry = run_xtb_step(ts_dir, geometry, 'hess', args, executable, expected_elements, safety_profile='ts_candidate')
    steps.append(ts_rec)
    imag = list(ts_rec['summary'].get('imaginary_frequencies_cm-1') or [])
    extra = {
        'ts_gradient_norm_hartree_per_bohr': ts_rec['summary'].get('gradient_norm_hartree_per_bohr'),
    }
    if len(imag) != 1:
        verification = build_ts_diagnostics(
            ts_energy=ts_rec['energy_hartree'],
            ts_free_energy=ts_rec['free_energy_hartree'],
            imag_freqs=imag,
            endpoint_source='mode_displacement',
            extra={**extra, 'outcome_status': 'not_single_imaginary_mode'},
        )
        return steps, geometry, verification

    modes = parse_g98_modes(ts_dir / 'g98.out', len(expected_elements))
    imag_modes = [m for m in modes if m[0] < 0.0]
    if not imag_modes:
        raise RuntimeError('xTB reported a single TS imaginary mode but g98.out normal modes could not be parsed')

    ts_freq, vec = min(imag_modes, key=lambda item: item[0])
    ts_atoms = read_xyz(geometry)
    plus_in = out / 'ts_plus_seed.xyz'
    minus_in = out / 'ts_minus_seed.xyz'
    write_xyz(plus_in, displace_geometry(ts_atoms, vec, args.disp_step, sign=+1.0), f'TS +disp ({ts_freq:.2f} cm-1)')
    write_xyz(minus_in, displace_geometry(ts_atoms, vec, args.disp_step, sign=-1.0), f'TS -disp ({ts_freq:.2f} cm-1)')
    total_cpus = int(os.environ.get('CORAGENT_JOB_CPUS') or '1')
    per_branch = max(1, total_cpus // 2)
    if total_cpus >= 2:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_plus = pool.submit(run_xtb_step, out / 'endpoint_plus', plus_in, 'ohess', args, executable, expected_elements, per_branch)
            f_minus = pool.submit(run_xtb_step, out / 'endpoint_minus', minus_in, 'ohess', args, executable, expected_elements, per_branch)
            plus_rec, plus_geom = f_plus.result()
            minus_rec, minus_geom = f_minus.result()
    else:
        plus_rec, plus_geom = run_xtb_step(out / 'endpoint_plus', plus_in, 'ohess', args, executable, expected_elements, 1)
        minus_rec, minus_geom = run_xtb_step(out / 'endpoint_minus', minus_in, 'ohess', args, executable, expected_elements, 1)
    steps.extend([plus_rec, minus_rec])
    shutil.copyfile(plus_geom, out / 'endpoint_plus.xyz')
    shutil.copyfile(minus_geom, out / 'endpoint_minus.xyz')
    verification = build_ts_diagnostics(
        ts_energy=ts_rec['energy_hartree'],
        ts_free_energy=ts_rec['free_energy_hartree'],
        imag_freqs=imag,
        plus_energy=plus_rec['energy_hartree'],
        plus_free_energy=plus_rec['free_energy_hartree'],
        plus_imag_count=plus_rec['summary'].get('imaginary_frequency_count'),
        minus_energy=minus_rec['energy_hartree'],
        minus_free_energy=minus_rec['free_energy_hartree'],
        minus_imag_count=minus_rec['summary'].get('imaginary_frequency_count'),
        plus_atoms=read_xyz(plus_geom),
        minus_atoms=read_xyz(minus_geom),
        endpoint_source='mode_displacement',
        extra=extra,
    )
    return steps, geometry, verification


def _run_ts_opt_verify(out: Path, seed_geom: Path, args, executable: str, expected_elements: list[str]):
    """Optimize candidate to a true first-order saddle via P-RFO + Bofill/exact Hessian, then verify endpoints."""
    import numpy as np

    n_atoms = len(expected_elements)
    cur_atoms = read_xyz(seed_geom)
    coords_bohr = np.array([[x, y, z] for _, x, y, z in cur_atoms], dtype=float) / BOHR_TO_ANGSTROM
    opt_root = out / 'ts_opt'
    opt_root.mkdir(parents=True, exist_ok=True)

    history = []
    hess = None
    prev_coords = None
    prev_grad = None
    follow_vec = None
    converged = False
    cur_geom = seed_geom
    last_grad_max = None
    last_grad_norm = None

    for step_idx in range(args.max_ts_steps):
        iter_dir = opt_root / f'step_{step_idx:03d}'
        iter_dir.mkdir(parents=True, exist_ok=True)
        cur_geom = iter_dir / 'geom.xyz'
        coords_ang = coords_bohr * BOHR_TO_ANGSTROM
        write_xyz(
            cur_geom,
            [(elem, float(c[0]), float(c[1]), float(c[2])) for elem, c in zip(expected_elements, coords_ang)],
            f'ts-opt-verify step {step_idx}',
        )
        grad_rec, _ = run_xtb_step(iter_dir / 'grad', cur_geom, 'grad', args, executable, expected_elements, safety_profile='ts_candidate')
        grad = parse_xtb_gradient(iter_dir / 'grad' / 'gradient', n_atoms)
        grad_max = float(np.max(np.abs(grad)))
        grad_norm = float(np.linalg.norm(grad))
        last_grad_max, last_grad_norm = grad_max, grad_norm

        if hess is None or (step_idx % args.hess_recalc == 0):
            run_xtb_step(iter_dir / 'hess', cur_geom, 'hess', args, executable, expected_elements, safety_profile='ts_candidate')
            hess = parse_xtb_hessian(iter_dir / 'hess' / 'hessian', n_atoms)
            hess_source = 'exact'
        else:
            hess = bofill_update(hess, coords_bohr - prev_coords, grad - prev_grad)
            hess_source = 'bofill'

        dx_bohr, diag = prfo_step(coords_bohr, grad, hess, max_step_bohr=args.max_step_bohr, follow_vec=follow_vec)
        if grad_max <= args.grad_tol and hess_source != 'exact':
            run_xtb_step(iter_dir / 'hess_verify', cur_geom, 'hess', args, executable, expected_elements, safety_profile='ts_candidate')
            hess = parse_xtb_hessian(iter_dir / 'hess_verify' / 'hessian', n_atoms)
            hess_source = 'exact_verified'
            dx_bohr, diag = prfo_step(coords_bohr, grad, hess, max_step_bohr=args.max_step_bohr, follow_vec=follow_vec)

        history.append({
            'step': step_idx,
            'energy_hartree': grad_rec['energy_hartree'],
            'grad_max_au': grad_max,
            'grad_norm_au': grad_norm,
            'hessian_source': hess_source,
            'lowest_eigenvalue_au': diag['lowest_eigenvalue_au'],
            'negative_eigenvalue_count': diag['negative_eigenvalue_count'],
        })

        if grad_max <= args.grad_tol and diag['negative_eigenvalue_count'] == 1:
            converged = True
            break

        follow_vec = diag['followed_mode_vector']
        history[-1]['step_norm_bohr'] = diag['step_norm_bohr']
        if step_idx + 1 < args.max_ts_steps:
            prev_coords = coords_bohr.copy()
            prev_grad = grad.copy()
            coords_bohr = coords_bohr + dx_bohr

    ts_opt_geom = out / 'ts_opt.xyz'
    coords_ang = coords_bohr * BOHR_TO_ANGSTROM
    write_xyz(
        ts_opt_geom,
        [(elem, float(c[0]), float(c[1]), float(c[2])) for elem, c in zip(expected_elements, coords_ang)],
        f'P-RFO TS geometry converged={converged} grad_max={last_grad_max:.6e}',
    )
    ts_opt_summary = {
        'optimizer': 'prfo_bofill_xtb',
        'converged': converged,
        'steps': len(history),
        'grad_tol_au': args.grad_tol,
        'final_grad_max_au': last_grad_max,
        'final_grad_norm_au': last_grad_norm,
        'history': history,
    }
    verify_steps, verified_geom, verification = _run_ts_verify_from_geometry(
        out, ts_opt_geom, args, executable, expected_elements, ts_dir_name='ts_hess',
    )
    verification['ts_optimization_converged'] = converged
    verification['ts_final_grad_max_au'] = last_grad_max
    return verify_steps, verified_geom, ts_opt_summary, verification


def _run_conformer_screen(out: Path, source: Path, args, executable: str):
    frames = read_xyz_ensemble(source)
    expected_elements = [a[0] for a in frames[0][1]]
    validate_electronic_state(frames[0][1], args.charge, args.multiplicity)
    unique = deduplicate_conformers(
        frames, rmsd_threshold=args.rmsd_threshold,
    )
    all_unique = unique
    unique = all_unique[:args.max_conformers] if args.max_conformers is not None else all_unique
    total_cpus = int(os.environ.get('CORAGENT_JOB_CPUS') or '1')
    workers = max(1, min(total_cpus, len(unique)))
    per_worker_cpus = max(1, total_cpus // workers)

    def eval_one(entry):
        orig_idx, comment, atoms = entry
        conf_id = f'conf_{orig_idx:03d}'
        conf_dir = out / conf_id
        conf_dir.mkdir(parents=True, exist_ok=True)
        seed_path = conf_dir / 'seed.xyz'
        write_xyz(seed_path, atoms, comment or conf_id)
        try:
            steps, final_rec, final_geom, refinement = _run_ohess_refine(
                conf_dir, seed_path, args, executable, expected_elements, parallel_cpus=per_worker_cpus,
            )
            return {
                'conformer_id': conf_id,
                'input_index': orig_idx,
                'converged': True,
                'energy_hartree': final_rec['energy_hartree'],
                'free_energy_hartree': final_rec['free_energy_hartree'],
                'imaginary_frequency_count': final_rec['summary'].get('imaginary_frequency_count', 0),
                'lowest_frequency_cm-1': final_rec['summary'].get('lowest_frequency_cm-1'),
                'refinement_attempts': refinement['attempts'],
                'geometry_path': str(final_geom.relative_to(out)),
                'geometry_sha256': digest(final_geom),
                '_final_geom': final_geom,
                '_steps': steps,
            }
        except Exception as exc:
            return {
                'conformer_id': conf_id,
                'input_index': orig_idx,
                'converged': False,
                'error': f'{type(exc).__name__}: {exc}',
                '_final_geom': None,
                '_steps': [],
            }

    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            evaluated = list(pool.map(eval_one, unique))
    else:
        evaluated = [eval_one(entry) for entry in unique]

    all_steps = []
    public_rows = []
    geom_by_id = {}
    for row in evaluated:
        all_steps.extend(row.pop('_steps'))
        gpath = row.pop('_final_geom')
        if gpath is not None:
            geom_by_id[row['conformer_id']] = gpath
        public_rows.append(row)

    # Post-optimization deduplication of converged minima to avoid double-counting identical basins.
    minima_rows = [
        r for r in public_rows
        if r.get('converged') is True and type(r.get('imaginary_frequency_count')) is int and r['imaginary_frequency_count'] == 0
    ]
    minima_rows.sort(key=lambda r: (r['free_energy_hartree'] if r.get('free_energy_hartree') is not None else r['energy_hartree']))
    kept_minima: list[tuple[dict, list]] = []
    n_post_opt_duplicates = 0
    for row in minima_rows:
        atoms = read_xyz(geom_by_id[row['conformer_id']])
        matched_id = None
        for kept_row, kept_atoms in kept_minima:
            if rmsd_atoms(atoms, kept_atoms, align=True) < args.rmsd_threshold and abs(row['energy_hartree'] - kept_row['energy_hartree']) < 1e-3:
                matched_id = kept_row['conformer_id']
                break
        if matched_id is not None:
            row['duplicate_of'] = matched_id
            n_post_opt_duplicates += 1
        else:
            kept_minima.append((row, atoms))

    ensemble = compute_boltzmann_ensemble(public_rows, temperature_k=args.temperature)
    ensemble['n_input_frames'] = len(frames)
    ensemble['n_after_dedup'] = len(all_unique)
    ensemble['coverage'] = {'scope': 'provided input ensemble, not exhaustive chemical sampling',
        'evaluation_budget': args.max_conformers, 'evaluated': len(unique),
        'deferred_input_indices': [row[0] for row in all_unique[len(unique):]],
        'complete_for_input': len(unique) == len(all_unique),
        'termination_reason': 'input_exhausted' if len(unique) == len(all_unique) else 'evaluation_budget'}
    ensemble['n_post_opt_duplicates'] = n_post_opt_duplicates
    ensemble['rmsd_threshold_angstrom'] = args.rmsd_threshold

    ranked_frames = []
    for item in ensemble['conformers']:
        cid = item['conformer_id']
        w = item.get('boltzmann_weight')
        if cid in geom_by_id and isinstance(w, float):
            ranked_frames.append((f"{cid} E={item['energy_hartree']:.8f} w={w:.4f}", read_xyz(geom_by_id[cid])))
    if ranked_frames:
        write_xyz_ensemble(out / 'conformers.xyz', ranked_frames)
    best_id = ensemble.get('lowest_conformer_id')
    best_geom = geom_by_id.get(best_id) if best_id else None
    if best_geom is None:
        fallback = out / 'input_first.xyz'
        write_xyz(fallback, frames[0][1], frames[0][0])
        best_geom = fallback
    return all_steps, best_geom, ensemble


def main():
    a = parse_arguments()
    out = None
    result = None
    try:
        if a.multiplicity < 1:
            raise ValueError('multiplicity must be positive')
        executable = shutil.which(a.executable)
        if not executable:
            raise ValueError('configured xTB executable unavailable after activation')

        if a.task == 'conformer-screen':
            raw_source = Path(a.xyz)
            if raw_source.is_symlink() or not raw_source.is_file():
                raise ValueError(f'XYZ input must be a regular file (not a symbolic link): {a.xyz}')
            source = raw_source.resolve()
            out = Path(a.output_dir).resolve()
            out.mkdir(parents=True, exist_ok=True)
            if any(out.iterdir()):
                raise ValueError('output directory must be empty; use a new attempt directory')
            shutil.copyfile(source, out / 'input.xyz')
            result = new_result(a, 'GFN2-xTB', None, source)
            steps, geometry, ensemble = _run_conformer_screen(out, source, a, executable)
            result['steps'].extend(steps)
            result['conformer_ensemble'] = ensemble
            if ensemble['n_valid_minima'] == 0:
                raise RuntimeError('no conformer converged to a valid minimum without imaginary frequencies')
        else:
            out, atoms, result = prepare(a, 'GFN2-xTB')
            expected_elements = [x[0] for x in atoms]
            geometry = out / 'input.xyz'

            if a.task in {'opt', 'sp', 'opt-sp', 'hess', 'ohess'}:
                seq = ['opt', 'sp'] if a.task == 'opt-sp' else [a.task]
                for mode in seq:
                    rec, geometry = run_xtb_step(out / mode, geometry, mode, a, executable, expected_elements)
                    result['steps'].append(rec)

            elif a.task == 'ohess-refine':
                steps, _rec, geometry, refinement = _run_ohess_refine(out, geometry, a, executable, expected_elements)
                result['steps'].extend(steps)
                result['refinement'] = refinement

            elif a.task == 'ts-verify':
                steps, geometry, verification = _run_ts_verify_from_geometry(out, geometry, a, executable, expected_elements)
                result['steps'].extend(steps)
                result['ts_diagnostics'] = verification

            elif a.task == 'ts-opt-verify':
                steps, geometry, ts_opt_summary, verification = _run_ts_opt_verify(out, geometry, a, executable, expected_elements)
                result['steps'].extend(steps)
                result['ts_optimization'] = ts_opt_summary
                result['ts_diagnostics'] = verification
                if not ts_opt_summary['converged']:
                    raise RuntimeError(
                        f"P-RFO TS optimization did not converge to a first-order saddle within {a.max_ts_steps} steps "
                        f"(grad_max={ts_opt_summary['final_grad_max_au']:.6e} Eh/bohr)"
                    )

        shutil.copyfile(geometry, out / 'geometry.xyz')
        finish(out, result, __file__)
        return 0
    except Exception as exc:
        if out is not None and result is not None:
            finish(out, result, __file__, exc)
        print(f'{type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
