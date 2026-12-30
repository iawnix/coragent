"""Explicit Gaussian opt/SP/opt-freq/refinement/TS-IRC-verify with convergence validation."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
from science import prepare, read_xyz, digest, finish, write_json
from workflow_ops import build_ts_diagnostics, displace_geometry
from gaussian_io import (
    classify_gaussian_failure,
    parse_irc_path,
    parse_log,
    require_supported_energy,
    write_gjf,
    write_xyz,
)
from cli import parse_arguments
from geometry_safety import assess, require_safe


def validate(summary, task, method, basis):
    if summary.get('numerical_parser', {}).get('status') == 'conflict':
        raise ValueError('Gaussian numerical parsers disagree; review source before recalculating')
    compact = re.sub(r'\s+', '', str(summary.get('gaussian_route') or '')).lower()
    if f'{method}/{basis}'.lower() not in compact:
        raise ValueError('Gaussian output route does not match requested method/basis')
    if task in {'opt', 'opt-freq', 'ts-opt-freq'} and not summary['optimization_completed']:
        raise ValueError('Gaussian optimization lacks converged stationary point evidence')
    if task in {'opt-freq', 'ts-opt-freq'} and not summary.get('frequency_count'):
        raise ValueError('Gaussian frequency calculation produced no harmonic modes')
    return require_supported_energy(summary)


def _route_for(task, args):
    scrf = f' SCRF=(SMD,Solvent={args.solvent})' if args.solvent else ''
    if task == 'opt':
        kw = 'Opt=Tight'
    elif task == 'sp':
        kw = 'SP'
    elif task == 'opt-freq':
        kw = 'Opt=Tight Freq'
    elif task == 'ts-opt-freq':
        kw = 'Opt=(TS,CalcFC,NoEigenTest,Tight) Freq NoSymm'
    elif task == 'irc-forward':
        algo = (getattr(args, 'irc_algorithm', 'lqa') or 'lqa').upper()
        kw = f'IRC=(Forward,{algo},CalcFC,MaxPoints={args.irc_maxpoints}) NoSymm'
    elif task == 'irc-reverse':
        algo = (getattr(args, 'irc_algorithm', 'lqa') or 'lqa').upper()
        kw = f'IRC=(Reverse,{algo},CalcFC,MaxPoints={args.irc_maxpoints}) NoSymm'
    else:
        raise ValueError(f'unsupported Gaussian step task: {task}')
    return f'#p {args.method}/{args.basis} {kw} SCF=Tight Int=UltraFine{scrf}'


def _run_gaussian_step(step_dir: Path, geometry: Path, task: str, args, executable: str, expected_elements: list[str], result: dict):
    step_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(geometry, step_dir / 'input.xyz')
    current_atoms = read_xyz(geometry)
    safety_profile = 'ts_candidate' if task == 'ts-opt-freq' else 'general'
    safety = assess([atom[0] for atom in current_atoms], [atom[1:] for atom in current_atoms], profile=safety_profile)
    require_safe(safety)
    result['geometry_safety'] = {'status': 'passed', 'input': safety}
    route = _route_for(task, args)
    write_gjf(
        step_dir / 'input.gjf',
        f'Skill calculation ({task})',
        current_atoms,
        route,
        args.charge,
        args.multiplicity,
        args.threads,
        f'{args.memory_mb}MB',
        'wavefunction.chk',
        [],
    )
    scratch_dir = None
    run_env = os.environ.copy()
    if not run_env.get('GAUSS_SCRDIR'):
        scratch_dir = Path(tempfile.mkdtemp(prefix='g16-scr-'))
        run_env['GAUSS_SCRDIR'] = str(scratch_dir)
    try:
        with (step_dir / 'input.gjf').open('rb') as source, (step_dir / 'gaussian.out').open('wb') as log:
            run = subprocess.run([executable], cwd=step_dir, stdin=source, stdout=log, stderr=subprocess.STDOUT, env=run_env)
    finally:
        if scratch_dir is not None:
            shutil.rmtree(scratch_dir, ignore_errors=True)
    attempt = result['last_attempt'] = {
        'task': task, 'step_dir': step_dir.name, 'program_returncode': run.returncode,
        'execution_status': 'failed' if run.returncode else 'succeeded',
        'parsing': {'status': 'not_run'}, 'check_status': 'not_assessed', 'geometry': None,
    }
    try:
        log_path = step_dir / 'gaussian.out'
        failure = classify_gaussian_failure(log_path.read_text(encoding='utf-8', errors='replace'), run.returncode)
        if failure is not None:
            attempt['execution_diagnostics'] = failure
        parsed = parse_log(log_path, expected_route=route)
        write_json(step_dir / 'parsed.json', parsed)
        summary = attempt['summary'] = parsed['summary']
        if parsed['atoms']:
            write_xyz(step_dir / 'last_geometry.xyz', parsed['atoms'], 'Last Gaussian geometry; see parsed.json for completion')
            attempt['geometry'] = f'{step_dir.name}/last_geometry.xyz'
        attempt['parsing']['status'] = 'completed'
    except Exception as exc:
        attempt['parsing'] = {'status': 'failed', 'exception_type': type(exc).__name__}
        raise
    if run.returncode:
        raise RuntimeError(f'Gaussian {task} exited {run.returncode}')
    if not summary['normal_termination'] or summary['error_termination']:
        attempt['execution_status'] = 'failed'
        raise ValueError('Gaussian did not terminate normally')
    attempt['check_status'] = 'not_satisfied'
    energy = validate(summary, task, args.method, args.basis)
    out_geom = geometry
    if task in {'opt', 'opt-freq', 'ts-opt-freq'}:
        if [x[0] for x in parsed['atoms']] != expected_elements:
            raise ValueError('optimized geometry missing or atom order changed')
        out_geom = step_dir / 'geometry.xyz'
        write_xyz(out_geom, parsed['atoms'], f'Optimized Gaussian geometry ({task}); angstrom')
    attempt['check_status'] = 'satisfied'
    step_rec = {
        'task': task,
        'step_dir': step_dir.name,
        'input_sha256': digest(step_dir / 'input.xyz'),
        'energy_hartree': energy,
        'free_energy_hartree': parsed['summary'].get('electronic_plus_thermal_free_energy_hartree'),
        'geometry_sha256': digest(out_geom),
        'geometry_safety': safety,
        'summary': parsed['summary'],
    }
    return step_rec, out_geom, parsed


def _lowest_imag_mode_from_parsed(parsed: dict, atom_count: int):
    modes = parsed.get('normal_modes') or []
    imag_modes = [
        m for m in modes
        if float(m['frequency_cm-1']) < 0.0 and len(m.get('displacements') or []) == atom_count
    ]
    if not imag_modes:
        return None
    lowest = min(imag_modes, key=lambda m: float(m['frequency_cm-1']))
    vec = [(float(dx), float(dy), float(dz)) for dx, dy, dz in lowest['displacements']]
    return float(lowest['frequency_cm-1']), vec


def _try_irc_endpoint(step_dir: Path, ts_geom: Path, task: str, args, executable: str, expected_elements: list[str]):
    step_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ts_geom, step_dir / 'input.xyz')
    ts_atoms = read_xyz(ts_geom)
    safety = assess([atom[0] for atom in ts_atoms], [atom[1:] for atom in ts_atoms], profile='ts_candidate')
    require_safe(safety)
    route = _route_for(task, args)
    write_gjf(
        step_dir / 'input.gjf',
        f'Skill IRC ({task})',
        ts_atoms,
        route,
        args.charge,
        args.multiplicity,
        args.threads,
        f'{args.memory_mb}MB',
        'wavefunction.chk',
        [],
    )
    with (step_dir / 'input.gjf').open('rb') as source, (step_dir / 'gaussian.out').open('wb') as log:
        run = subprocess.run([executable], cwd=step_dir, stdin=source, stdout=log, stderr=subprocess.STDOUT)
    text = (step_dir / 'gaussian.out').read_text(encoding='utf-8', errors='replace')
    failure = classify_gaussian_failure(text, run.returncode)
    lines = text.splitlines()
    normal_term = 'Normal termination of Gaussian' in text
    error_term = 'Error termination' in text
    try:
        irc = parse_irc_path(lines, route)
        write_json(step_dir / 'irc_path.json', irc)
    except Exception as exc:
        info = {
            'task': task,
            'returncode': run.returncode,
            'normal_termination': normal_term,
            'error_termination': error_term,
            'error': f'{type(exc).__name__}: {exc}',
            'point_count': 0,
        }
        if failure is not None:
            info['execution_diagnostics'] = failure
        return None, info
    atoms = irc.get('endpoint_atoms') or []
    energies = [
        p.get('electronic_energy_hartree') if p.get('electronic_energy_hartree') is not None else p.get('energy_hartree')
        for p in (irc.get('points') or [])
        if isinstance(p, dict) and (p.get('electronic_energy_hartree') is not None or p.get('energy_hartree') is not None)
    ]
    energy_descended = (len(energies) < 2) or (energies[-1] <= energies[0] + 1e-5)
    info = {
        'task': task,
        'returncode': run.returncode,
        'normal_termination': normal_term,
        'error_termination': error_term,
        'point_count': irc.get('point_count', 0),
        'stop_reason': irc.get('stop_reason'),
        'path_complete_marker': irc.get('path_complete_marker'),
        'max_points_reached': irc.get('max_points_reached'),
        'energy_descended': energy_descended,
    }
    if failure is not None:
        info['execution_diagnostics'] = failure
    if (
        run.returncode == 0
        and normal_term
        and not error_term
        and atoms
        and [a[0] for a in atoms] == expected_elements
        and irc.get('point_count', 0) >= 2
        and energy_descended
        and (
            args.endpoint_policy == 'endpoint_relaxation'
            or (irc.get('path_complete_marker') is True and irc.get('max_points_reached') is not True)
        )
    ):
        ep_seed = step_dir / 'irc_endpoint.xyz'
        write_xyz(ep_seed, atoms, f'Gaussian {task} endpoint (points={irc["point_count"]})')
        return ep_seed, info
    return None, info


def main():
    a = parse_arguments()
    out = None
    result = None
    try:
        if a.multiplicity < 1 or a.threads < 1 or a.memory_mb < 1:
            raise ValueError('invalid multiplicity/resources')
        if not all(re.fullmatch(r'[A-Za-z0-9+*(),._-]+', v) for v in [a.method, a.basis]):
            raise ValueError('method/basis must be single Gaussian route tokens')
        if a.input_gjf:
            from input_job import run_input
            return run_input(a)
        out, atoms, result = prepare(a, a.method, a.basis)
        expected_elements = [x[0] for x in atoms]
        executable = shutil.which(a.executable)
        if not executable:
            raise ValueError('configured Gaussian executable unavailable after activation')
        geometry = out / 'input.xyz'

        if a.task in {'opt', 'sp', 'opt-sp', 'opt-freq'}:
            seq = ['opt', 'sp'] if a.task == 'opt-sp' else [a.task]
            for task in seq:
                rec, geometry, _parsed = _run_gaussian_step(out / task, geometry, task, a, executable, expected_elements, result)
                result['steps'].append(rec)

        elif a.task == 'opt-freq-refine':
            cur_dir = out / 'opt_freq_0'
            rec, geometry, parsed = _run_gaussian_step(cur_dir, geometry, 'opt-freq', a, executable, expected_elements, result)
            result['steps'].append(rec)
            initial_imag = list(rec['summary'].get('imaginary_frequencies_cm-1') or [])
            attempts = 0
            while (rec['summary'].get('imaginary_frequency_count') or 0) > 0 and attempts < a.max_refine:
                mode_info = _lowest_imag_mode_from_parsed(parsed, len(expected_elements))
                if mode_info is None:
                    raise RuntimeError('Gaussian reported imaginary frequencies but frame-aligned normal modes could not be parsed')
                attempts += 1
                lowest_freq, vec = mode_info
                sign = 1.0 if attempts % 2 == 1 else -1.0
                disp_path = out / f'displaced_{attempts}.xyz'
                write_xyz(disp_path, displace_geometry(read_xyz(geometry), vec, a.disp_step, sign=sign), f'displaced {lowest_freq:.2f} cm-1 sign={sign:+.0f}')
                cur_dir = out / f'opt_freq_refine_{attempts}'
                rec, geometry, parsed = _run_gaussian_step(cur_dir, disp_path, 'opt-freq', a, executable, expected_elements, result)
                result['steps'].append(rec)
            final_imag = list(rec['summary'].get('imaginary_frequencies_cm-1') or [])
            result['refinement'] = {
                'attempts': attempts,
                'eliminated': len(final_imag) == 0,
                'outcome_status': 'no_imaginary_modes' if len(final_imag) == 0 else 'uneliminated_imaginary_mode',
                'initial_imaginary_cm-1': initial_imag,
                'final_imaginary_cm-1': final_imag,
            }

        elif a.task == 'ts-irc-verify':
            ts_dir = out / 'ts_opt_freq'
            ts_rec, ts_geom, ts_parsed = _run_gaussian_step(ts_dir, geometry, 'ts-opt-freq', a, executable, expected_elements, result)
            result['steps'].append(ts_rec)
            shutil.copyfile(ts_geom, out / 'ts_opt.xyz')
            geometry = ts_geom
            imag = list(ts_rec['summary'].get('imaginary_frequencies_cm-1') or [])
            if len(imag) != 1:
                result['ts_diagnostics'] = build_ts_diagnostics(
                    ts_energy=ts_rec['energy_hartree'],
                    ts_free_energy=ts_rec['free_energy_hartree'],
                    imag_freqs=imag,
                    endpoint_source='none',
                    extra={'outcome_status': 'not_single_imaginary_mode'},
                )
            else:
                endpoint_source = a.endpoint_policy
                if a.endpoint_policy == 'mode_displacement':
                    mode_info = _lowest_imag_mode_from_parsed(ts_parsed, len(expected_elements))
                    if mode_info is None:
                        raise RuntimeError('Gaussian TS normal modes could not be parsed')
                    ts_freq, vec = mode_info
                    ts_atoms = read_xyz(ts_geom)
                    fwd_seed, rev_seed = out / 'ts_plus_seed.xyz', out / 'ts_minus_seed.xyz'
                    write_xyz(fwd_seed, displace_geometry(ts_atoms, vec, a.disp_step, sign=+1.0), f'TS +disp ({ts_freq:.2f} cm-1)')
                    write_xyz(rev_seed, displace_geometry(ts_atoms, vec, a.disp_step, sign=-1.0), f'TS -disp ({ts_freq:.2f} cm-1)')
                    fwd_info = rev_info = {'method': 'mode_displacement', 'irc_performed': False}
                else:
                    fwd_seed, fwd_info = _try_irc_endpoint(out / 'irc_forward', ts_geom, 'irc-forward', a, executable, expected_elements)
                    rev_seed, rev_info = _try_irc_endpoint(out / 'irc_reverse', ts_geom, 'irc-reverse', a, executable, expected_elements)
                    result['irc_paths'] = {'policy': a.endpoint_policy, 'forward': fwd_info, 'reverse': rev_info}
                    if fwd_seed is None or rev_seed is None:
                        raise RuntimeError(f'IRC evidence does not satisfy {a.endpoint_policy}; inspect both paths and choose an explicit new calculation')
                plus_rec, plus_geom, _ = _run_gaussian_step(out / 'endpoint_plus', fwd_seed, 'opt-freq', a, executable, expected_elements, result)
                minus_rec, minus_geom, _ = _run_gaussian_step(out / 'endpoint_minus', rev_seed, 'opt-freq', a, executable, expected_elements, result)
                result['steps'].extend([plus_rec, minus_rec])
                shutil.copyfile(plus_geom, out / 'endpoint_plus.xyz')
                shutil.copyfile(minus_geom, out / 'endpoint_minus.xyz')
                result['ts_diagnostics'] = build_ts_diagnostics(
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
                    endpoint_source=endpoint_source,
                    extra={'irc_forward': fwd_info, 'irc_reverse': rev_info},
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
