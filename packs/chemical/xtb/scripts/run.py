"""Run and validate GFN2-xTB SP, opt, Hessian, imaginary-mode refinement, and TS endpoint verification."""
from concurrent.futures import ThreadPoolExecutor
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
from science import prepare, read_xyz, digest, finite_energy, finish, write_json
from parser import parse_xtb_artifacts
from cli import parse_arguments

HARTREE_TO_KCAL = 627.5094740631


def validate(summary, parser_task):
    if str(summary.get('method', '')).upper().replace('-', '') != 'GFN2XTB':
        raise ValueError('output does not identify GFN2-xTB')
    if not summary['execution_completed'] or not summary['scc_converged'] or summary['missing_artifacts']:
        raise ValueError('xTB did not terminate with converged SCC and required outputs')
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


def write_xyz(path: Path, atoms: list[tuple[str, float, float, float]], comment: str) -> None:
    lines = [str(len(atoms)), comment]
    for elem, x, y, z in atoms:
        lines.append(f'{elem:<2s} {x:16.10f} {y:16.10f} {z:16.10f}')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def displace_geometry(
    atoms: list[tuple[str, float, float, float]],
    vector: list[tuple[float, float, float]],
    step_angstrom: float,
    sign: float = 1.0,
) -> list[tuple[str, float, float, float]]:
    max_norm = max((math.sqrt(dx * dx + dy * dy + dz * dz) for dx, dy, dz in vector), default=0.0)
    if max_norm <= 1e-12:
        raise ValueError('normal mode eigenvector is zero')
    scale = (sign * step_angstrom) / max_norm
    return [
        (elem, x + scale * dx, y + scale * dy, z + scale * dz)
        for (elem, x, y, z), (dx, dy, dz) in zip(atoms, vector)
    ]


def rmsd_atoms(a: list[tuple[str, float, float, float]], b: list[tuple[str, float, float, float]]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    acc = sum((xa - xb) ** 2 + (ya - yb) ** 2 + (za - zb) ** 2 for (_, xa, ya, za), (_, xb, yb, zb) in zip(a, b))
    return math.sqrt(acc / len(a))


def run_xtb_step(
    step_dir: Path,
    geometry: Path,
    mode: str,
    args,
    executable: str,
    expected_elements: list[str],
    parallel_cpus: int | None = None,
) -> tuple[dict, Path]:
    step_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(geometry, step_dir / 'input.xyz')
    command = [executable, 'input.xyz', '--gfn', '2', '--chrg', str(args.charge), '--uhf', str(args.multiplicity - 1)]
    if args.solvent:
        command += ['--alpb', args.solvent]
    cpus = parallel_cpus if parallel_cpus is not None else (int(os.environ['CORAGENT_JOB_CPUS']) if os.environ.get('CORAGENT_JOB_CPUS') else None)
    if cpus and cpus > 0:
        command += ['--parallel', str(cpus)]
    if mode == 'opt':
        command += ['--opt', args.opt_level]
        parser_task = 'opt'
    elif mode == 'sp':
        command += ['--sp']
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
    energy = validate(parsed['summary'], parser_task)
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
        'summary': parsed['summary'],
    }
    return step_record, out_geom


def main():
    a = parse_arguments()
    out = None
    try:
        if a.multiplicity < 1:
            raise ValueError('multiplicity must be positive')
        out, atoms, result = prepare(a, 'GFN2-xTB')
        expected_elements = [x[0] for x in atoms]
        executable = shutil.which(a.executable)
        if not executable:
            raise ValueError('configured xTB executable unavailable after activation')
        geometry = out / 'input.xyz'

        if a.task in {'opt', 'sp', 'opt-sp', 'hess', 'ohess'}:
            seq = ['opt', 'sp'] if a.task == 'opt-sp' else [a.task]
            for mode in seq:
                rec, geometry = run_xtb_step(out / mode, geometry, mode, a, executable, expected_elements)
                result['steps'].append(rec)

        elif a.task == 'ohess-refine':
            rec, geometry = run_xtb_step(out / 'ohess_0', geometry, 'ohess', a, executable, expected_elements)
            result['steps'].append(rec)
            initial_imag = list(rec['summary'].get('imaginary_frequencies_cm-1') or [])
            attempts = 0
            cur_step_dir = out / 'ohess_0'
            while (rec['summary'].get('imaginary_frequency_count') or 0) > 0 and attempts < a.max_refine:
                modes = parse_g98_modes(cur_step_dir / 'g98.out', len(atoms))
                imag_modes = [m for m in modes if m[0] < 0.0]
                if not imag_modes:
                    break
                attempts += 1
                lowest_freq, vec = min(imag_modes, key=lambda item: item[0])
                cur_atoms = read_xyz(geometry)
                sign = 1.0 if attempts % 2 == 1 else -1.0
                displaced = displace_geometry(cur_atoms, vec, a.disp_step, sign=sign)
                disp_path = out / f'displaced_{attempts}.xyz'
                write_xyz(disp_path, displaced, f'displaced along {lowest_freq:.2f} cm-1 sign={sign:+.0f}')
                cur_step_dir = out / f'ohess_refine_{attempts}'
                rec, geometry = run_xtb_step(cur_step_dir, disp_path, 'ohess', a, executable, expected_elements)
                result['steps'].append(rec)
            final_imag = list(rec['summary'].get('imaginary_frequencies_cm-1') or [])
            result['refinement'] = {
                'attempts': attempts,
                'eliminated': len(final_imag) == 0,
                'initial_imaginary_cm-1': initial_imag,
                'final_imaginary_cm-1': final_imag,
            }

        elif a.task == 'ts-verify':
            ts_dir = out / 'ts_hess'
            ts_rec, geometry = run_xtb_step(ts_dir, geometry, 'hess', a, executable, expected_elements)
            result['steps'].append(ts_rec)
            imag = list(ts_rec['summary'].get('imaginary_frequencies_cm-1') or [])
            verification = {
                'is_first_order_saddle': len(imag) == 1,
                'imaginary_frequency_count': len(imag),
                'imaginary_frequencies_cm-1': imag,
                'ts_energy_hartree': ts_rec['energy_hartree'],
                'ts_free_energy_hartree': ts_rec['free_energy_hartree'],
            }
            if len(imag) == 1:
                modes = parse_g98_modes(ts_dir / 'g98.out', len(atoms))
                imag_modes = [m for m in modes if m[0] < 0.0]
                if imag_modes:
                    ts_freq, vec = min(imag_modes, key=lambda item: item[0])
                    ts_atoms = read_xyz(geometry)
                    plus_in = out / 'ts_plus_seed.xyz'
                    minus_in = out / 'ts_minus_seed.xyz'
                    write_xyz(plus_in, displace_geometry(ts_atoms, vec, a.disp_step, sign=+1.0), f'TS +disp ({ts_freq:.2f} cm-1)')
                    write_xyz(minus_in, displace_geometry(ts_atoms, vec, a.disp_step, sign=-1.0), f'TS -disp ({ts_freq:.2f} cm-1)')
                    total_cpus = int(os.environ.get('CORAGENT_JOB_CPUS') or '1')
                    per_branch = max(1, total_cpus // 2)
                    if total_cpus >= 2:
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            f_plus = pool.submit(run_xtb_step, out / 'endpoint_plus', plus_in, 'ohess', a, executable, expected_elements, per_branch)
                            f_minus = pool.submit(run_xtb_step, out / 'endpoint_minus', minus_in, 'ohess', a, executable, expected_elements, per_branch)
                            plus_rec, plus_geom = f_plus.result()
                            minus_rec, minus_geom = f_minus.result()
                    else:
                        plus_rec, plus_geom = run_xtb_step(out / 'endpoint_plus', plus_in, 'ohess', a, executable, expected_elements, 1)
                        minus_rec, minus_geom = run_xtb_step(out / 'endpoint_minus', minus_in, 'ohess', a, executable, expected_elements, 1)
                    result['steps'].extend([plus_rec, minus_rec])
                    shutil.copyfile(plus_geom, out / 'endpoint_plus.xyz')
                    shutil.copyfile(minus_geom, out / 'endpoint_minus.xyz')
                    ep_rmsd = rmsd_atoms(read_xyz(plus_geom), read_xyz(minus_geom))
                    e_ts, g_ts = ts_rec['energy_hartree'], ts_rec['free_energy_hartree']
                    e_p, g_p = plus_rec['energy_hartree'], plus_rec['free_energy_hartree']
                    e_m, g_m = minus_rec['energy_hartree'], minus_rec['free_energy_hartree']
                    verification.update({
                        'endpoint_plus': {
                            'energy_hartree': e_p,
                            'free_energy_hartree': g_p,
                            'imaginary_frequency_count': plus_rec['summary'].get('imaginary_frequency_count'),
                            'delta_e_barrier_kcal': (e_ts - e_p) * HARTREE_TO_KCAL,
                            'delta_g_barrier_kcal': (g_ts - g_p) * HARTREE_TO_KCAL if (g_ts is not None and g_p is not None) else None,
                        },
                        'endpoint_minus': {
                            'energy_hartree': e_m,
                            'free_energy_hartree': g_m,
                            'imaginary_frequency_count': minus_rec['summary'].get('imaginary_frequency_count'),
                            'delta_e_barrier_kcal': (e_ts - e_m) * HARTREE_TO_KCAL,
                            'delta_g_barrier_kcal': (g_ts - g_m) * HARTREE_TO_KCAL if (g_ts is not None and g_m is not None) else None,
                        },
                        'endpoint_delta_e_kcal': (e_p - e_m) * HARTREE_TO_KCAL,
                        'endpoint_delta_g_kcal': (g_p - g_m) * HARTREE_TO_KCAL if (g_p is not None and g_m is not None) else None,
                        'endpoint_rmsd_angstrom': round(ep_rmsd, 6),
                        'distinct_endpoints': ep_rmsd > 0.15 or abs(e_p - e_m) > 1e-4,
                    })
            result['ts_verification'] = verification

        shutil.copyfile(geometry, out / 'geometry.xyz')
        finish(out, result, __file__)
        return 0
    except Exception as exc:
        if out is not None:
            finish(out, result, __file__, exc)
        print(f'{type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
