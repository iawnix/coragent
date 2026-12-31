"""Run an explicit Gaussian input without prescribing a research sequence."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from science import digest, write_json, new_result, finish
from gaussian_input import inspect_input
from gaussian_binding import inspect_binding, check_output_origin


def run_input(args, *, execution_only=False):
    source = Path(args.input_gjf).resolve()
    checked = inspect_input(source, args.method, args.basis, args.charge, args.multiplicity, args.threads, args.memory_mb)
    binding = inspect_binding(source, args.method, args.basis, args.charge, args.multiplicity)
    if binding:
        checked['references'] = sorted(set(checked['references']) | {binding['dependency']})
    out = Path(args.output_dir).resolve(); out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()): raise ValueError('output directory must be empty')
    shutil.copyfile(source, out/'input.gjf')
    for name in checked['references']:
        file = source.parent/name
        if not file.is_file(): raise ValueError(f'missing staged Gaussian dependency: {name}')
        target = out/name; target.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(file, target)
    if execution_only:
        result = {'schema_version': 'gaussian-execution/1', 'input_sha256': digest(source),
                  'scientific_validation': 'not_assessed',
                  'source_binding': {'status': 'not_assessed'}}
    else:
        result = new_result(args, args.method, args.basis, source)
        result['validation_requested'] = args.validation
    result.update(input=checked, normal_termination=None, execution_status='not_started', parsing={'status': 'not_run'},
                  check_status='not_assessed')
    error = None
    stage = 'execution'
    irc = None
    scratch_dir = None
    try:
        executable = shutil.which(args.executable)
        if not executable: raise ValueError('configured Gaussian executable unavailable after activation')
        run_env = os.environ.copy()
        if not run_env.get('GAUSS_SCRDIR'):
            scratch_dir = Path(tempfile.mkdtemp(prefix='g16-scr-'))
            run_env['GAUSS_SCRDIR'] = str(scratch_dir)
        with (out/'input.gjf').open('rb') as inp, (out/'gaussian.out').open('wb') as log:
            process = subprocess.run([executable], cwd=out, stdin=inp, stdout=log, stderr=subprocess.STDOUT, env=run_env)
        result['program_returncode'] = process.returncode
        result['execution_status'] = 'succeeded' if process.returncode == 0 else 'failed'
        if execution_only:
            # This receipt records the native process only. Do not infer Gaussian
            # termination, output origin, or a scientific verdict from its exit.
            if process.returncode:
                result['failure_stage'] = 'execution'
            write_json(out/'result.json', result)
            return process.returncode if process.returncode >= 0 else 128 - process.returncode

        stage = 'parsing'
        from gaussian_io import (
            classify_gaussian_failure, parse_log, parse_irc_log,
            write_irc_parse_artifacts, write_xyz, require_supported_energy,
        )
        gaussian_output = (out / 'gaussian.out').read_text(encoding='utf-8', errors='replace')
        failure = classify_gaussian_failure(gaussian_output, process.returncode)
        if failure is not None:
            result['execution_diagnostics'] = failure
        parsed = parse_log(out/'gaussian.out', expected_route=checked['routes'][-1])
        write_json(out/'parsed.json', parsed)
        result['parsing']['status'] = 'completed'
        summary = parsed['summary']; result['normal_termination'] = summary['normal_termination'] and not summary['error_termination']
        result['source_binding'] = check_output_origin(binding, out/'gaussian.out') if binding else {
            'status': 'not_assessed', 'reason': 'generic_input_without_ts_binding'}
        result['last_attempt'] = {'summary': summary, 'geometry': None}
        if parsed['atoms']:
            write_xyz(out/'last_geometry.xyz', parsed['atoms'], 'Last Gaussian geometry; see parsed.json for completion')
            result['last_attempt']['geometry'] = 'last_geometry.xyz'
        # Retain accepted IRC points even when the following corrector fails.
        if args.validation == 'irc':
            try:
                irc = parse_irc_log(out/'gaussian.out')
                write_irc_parse_artifacts(irc, out, 'gaussian', 'gaussian.out')
                result['irc'] = irc['summary']
            except ValueError as exc:
                result['irc'] = {'scientific_validation': 'not_assessed', 'parsing_error': str(exc)}
        if process.returncode or not result['normal_termination']:
            result['execution_status'] = 'failed'
            stage = 'execution'
            raise ValueError('Gaussian execution did not finish normally')
        stage = 'checks'
        if binding and result['source_binding']['status'] != 'verified':
            raise ValueError('Gaussian output origin differs from the bound TS/probe input')
        if summary.get('numerical_parser', {}).get('status') == 'conflict':
            raise ValueError('Gaussian numerical parsers disagree; review source before recalculating')
        if not summary['route_expectation'].get('matched'):
            raise ValueError('Gaussian route readback differs from the supplied input')
        result['energy_evidence'] = summary['energy_evidence']
        if args.validation == 'irc' and isinstance(irc, dict) and irc.get('endpoint_atoms'):
            write_xyz(out/'geometry.xyz', irc['endpoint_atoms'], 'Gaussian IRC final accepted geometry')
        elif parsed['atoms']:
            write_xyz(out/'geometry.xyz', parsed['atoms'], 'Gaussian final geometry')
        energy = require_supported_energy(summary)
        result['steps'].append({'task': args.validation, 'input_sha256': result['input_sha256'],
                                'energy_hartree': energy, 'summary': summary})
        if args.validation in {'opt', 'minimum', 'saddle'} and not summary['optimization_completed']:
            raise ValueError('missing converged stationary point evidence')
        if args.validation in {'frequency', 'minimum', 'saddle'}:
            if not summary['frequency_count']: raise ValueError('missing final frequency evidence')
            expected = {'minimum': 0, 'saddle': 1}.get(args.validation)
            if expected is not None and summary['imaginary_frequency_count'] != expected:
                raise ValueError(f'expected {expected} imaginary frequencies')
        if args.validation == 'irc':
            stage = 'checks'
            if result['irc'].get('parsing_error'): raise ValueError('IRC path/endpoint evidence missing')
        # Numeric checks do not establish mode direction, basin identity or a mechanism.
        result['limitations'] = ['Inspect mode vectors, route readback and endpoint identities before scientific claims. Normal termination alone is not validation.']
        result['check_status'] = 'satisfied'
        return_code = 0
    except Exception as exc:
        error = exc
        result['failure_stage'] = stage
        if stage == 'parsing':
            result['parsing'] = {'status': 'failed', 'exception_type': type(exc).__name__}
        elif stage == 'checks':
            result['check_status'] = 'not_satisfied'
        else:
            result['execution_status'] = 'failed'
        return_code = 1
    finally:
        if scratch_dir is not None:
            shutil.rmtree(scratch_dir, ignore_errors=True)
    if execution_only:
        result['error'] = {'type': type(error).__name__, 'message': str(error)}
        write_json(out/'result.json', result)
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
    else:
        finish(out, result, __file__, error)
    return return_code
