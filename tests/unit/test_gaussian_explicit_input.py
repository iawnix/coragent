import importlib.util
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
pytest.importorskip('numpy')

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT/'packs/chemical/scripts/gaussian'
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parents[1]/'_shared')]
spec = importlib.util.spec_from_file_location('gaussian_input_job', SCRIPTS/'input_job.py')
helper = importlib.util.module_from_spec(spec); spec.loader.exec_module(helper)


def gjf(path, route='Opt=(TS,CalcFC) Freq'):
    geometry = '0 1\nO 0 0 0\nH 0 0 1\nH 0 1 0\n\n'
    if 'QST2' in route.upper():
        body = 'reactant\n\n' + geometry + 'product\n\n' + geometry
    else:
        body = 'fixture\n\n' + geometry
    path.write_text('%nprocshared=12\n%mem=4000MB\n%chk=ts.chk\n#p M062X/6-31G** '+route+'\n\n' + body)
    return path


def test_explicit_gaussian_input_preserves_ts_and_irc_routes(tmp_path):
    for route in ['Opt=(TS,CalcFC) Freq', 'IRC=(Forward,CalcFC,MaxPoints=10)', 'Opt=QST2', 'Opt=ModRedundant']:
        path = gjf(tmp_path/'input.gjf', route)
        value = helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)
        assert route in value['routes'][0]
    with pytest.raises(ValueError, match='method/basis'):
        helper.inspect_input(path, 'HF', '6-31G**', 0, 1, 12, 4000)
    with pytest.raises(ValueError, match='nprocshared'):
        helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 24, 4000)
    path.write_text(path.read_text().replace('%chk=ts.chk', '%chk=../escape.chk'))
    with pytest.raises(ValueError, match='relative staged'):
        helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)


def test_explicit_gaussian_input_guards_irc_and_checkpoint_pitfalls(tmp_path):
    # Extensionless %oldchk/%chk paths can trigger Gaussian l1.exe segmentation faults.
    bad_oldchk = gjf(tmp_path / 'bad_oldchk.gjf', 'IRC=(Forward,LQA,CalcFC,MaxPoints=20)')
    bad_oldchk.write_text('%oldchk=inputs/artifacts/art_38/payload\n' + bad_oldchk.read_text())
    with pytest.raises(ValueError, match=r'must end with \.chk'):
        helper.inspect_input(bad_oldchk, 'M062X', '6-31G**', 0, 1, 12, 4000)

    bad_chk = gjf(tmp_path / 'bad_chk.gjf', 'Opt')
    bad_chk.write_text(bad_chk.read_text().replace('%chk=ts.chk', '%chk=ts_payload'))
    with pytest.raises(ValueError, match=r'must end with \.chk'):
        helper.inspect_input(bad_chk, 'M062X', '6-31G**', 0, 1, 12, 4000)

    # Non-restart IRC routes must declare a force-constant source.
    no_fc = gjf(tmp_path / 'no_fc.gjf', 'IRC=(Forward,LQA,MaxPoints=20,StepSize=10)')
    with pytest.raises(ValueError, match='force-constant source'):
        helper.inspect_input(no_fc, 'M062X', '6-31G**', 0, 1, 12, 4000)

    unrelated_readfc = gjf(tmp_path / 'unrelated_readfc.gjf', 'IRC=(Forward,MaxPoints=20,StepSize=10) Guess=ReadFC')
    with pytest.raises(ValueError, match='force-constant source'):
        helper.inspect_input(unrelated_readfc, 'M062X', '6-31G**', 0, 1, 12, 4000)

    # IRC=Restart does not require CalcFC/RCFC.
    restart = gjf(tmp_path / 'restart.gjf', 'IRC=(Restart,LQA,MaxPoints=40)')
    restart.write_text('%oldchk=prev.chk\n' + restart.read_text())
    assert 'prev.chk' in helper.inspect_input(restart, 'M062X', '6-31G**', 0, 1, 12, 4000)['references']

    # Plural MaxCycles= inside IRC=(...) is invalid in Gaussian (singular MaxCycle= is required).
    plural = gjf(tmp_path / 'plural.gjf', 'IRC=(Forward,LQA,CalcFC,MaxCycles=120)')
    with pytest.raises(ValueError, match='singular MaxCycle=N'):
        helper.inspect_input(plural, 'M062X', '6-31G**', 0, 1, 12, 4000)

    singular = gjf(tmp_path / 'singular.gjf', 'IRC=(Forward,LQA,CalcFC,MaxCycle=120)')
    assert 'MaxCycle=120' in helper.inspect_input(singular, 'M062X', '6-31G**', 0, 1, 12, 4000)['routes'][0]

    # RCFC, CalcAll, bare IRC=CalcFC, and nested Phase=(...) options are valid Gaussian syntax.
    rcfc = gjf(tmp_path / 'rcfc.gjf', 'IRC=(Forward,LQA,RCFC,MaxPoints=20)')
    rcfc_checked = helper.inspect_input(rcfc, 'M062X', '6-31G**', 0, 1, 12, 4000)
    assert 'ts.chk' in rcfc_checked['references']

    calcall = gjf(tmp_path / 'calcall.gjf', 'IRC=(Forward,LQA,CalcAll,MaxPoints=20)')
    assert 'CalcAll' in helper.inspect_input(calcall, 'M062X', '6-31G**', 0, 1, 12, 4000)['routes'][0]

    bare_fc = gjf(tmp_path / 'bare_fc.gjf', 'IRC=CalcFC')
    assert 'IRC=CalcFC' in helper.inspect_input(bare_fc, 'M062X', '6-31G**', 0, 1, 12, 4000)['routes'][0]

    nested = gjf(tmp_path / 'nested.gjf', 'IRC=(Forward,Phase=(1,2),CalcFC,MaxPoints=20)')
    assert 'Phase=(1,2)' in helper.inspect_input(nested, 'M062X', '6-31G**', 0, 1, 12, 4000)['routes'][0]

    # Invalid Algorithm=LQA syntax is caught before submission.
    bad_algo = gjf(tmp_path / 'bad_algo.gjf', 'IRC=(Forward,Algorithm=LQA,CalcFC,MaxPoints=20)')
    with pytest.raises(ValueError, match=r'does not accept Algorithm='):
        helper.inspect_input(bad_algo, 'M062X', '6-31G**', 0, 1, 12, 4000)


def test_qst_requires_complete_structure_sections(tmp_path):
    path = gjf(tmp_path/'input.gjf', 'Opt=QST3')
    with pytest.raises(ValueError, match='QST3 requires'):
        helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)


def test_qst_rejects_interpolation_collision_before_submission(tmp_path):
    path = tmp_path / 'qst_collision.gjf'
    body = ('reactant\n\n0 1\nC 0.0 0.0 0.0\nC 2.0 0.0 0.0\nC 4.0 0.0 0.0\n\n'
            'product\n\n0 1\nC 0.0 0.0 0.0\nC 4.0 0.0 0.0\nC 2.0 0.0 0.0\n\n')
    path.write_text('%nprocshared=12\n%mem=4000MB\n%chk=ts.chk\n'
                    '#p M062X/6-31G** Opt=QST2\n\n' + body)
    with pytest.raises(ValueError, match='QST path geometry safety failed'):
        helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)


@pytest.mark.parametrize('count', [2, 3])
def test_qst_serialization_roundtrip_preserves_mapped_coordinates_and_state(tmp_path, count):
    from gaussian_input import serialize_structures, verify_structures
    structures = [{'title': f'frame {i}', 'charge': 0, 'multiplicity': 1,
                   'atoms': [('C', 0., float(i), 0.), ('C', 1.6 + i, 0., 0.)]} for i in range(count)]
    body = serialize_structures(structures)
    path = tmp_path / 'qst.gjf'
    path.write_text(f'%nprocshared=12\n%mem=4000MB\n#p M062X/6-31G** Opt=QST{count}\n\n' + body)
    assert len(helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)['geometry_safety']['blocks']) == count
    # Same-element permutations are invisible to an element-order check.
    changed = body.replace('C 0.0 0.0 0.0\nC 1.6 0.0 0.0', 'C 1.6 0.0 0.0\nC 0.0 0.0 0.0', 1)
    with pytest.raises(ValueError, match='coordinates differ'):
        verify_structures(changed, structures)


def test_serializer_rejects_coordinates_that_would_be_silently_truncated():
    from gaussian_input import serialize_structures
    with pytest.raises(ValueError, match='three finite'):
        serialize_structures([{'title': 'bad', 'charge': 0, 'multiplicity': 1, 'atoms': [('H', 0, 0, 0, 4)]}])


@pytest.mark.parametrize('value', [0, -0.0, 1, -2, 1e-15, -1e20, 1.23456789123])
def test_cartesian_coordinates_are_real_literals_for_gaussian(value):
    from gaussian_input import serialize_structures
    body = serialize_structures([{'title': 'coordinate', 'charge': 0, 'multiplicity': 2,
                                  'atoms': [('H', value, 0, 0)]}])
    row = next(line for line in body.splitlines() if line.startswith('H ')).split()[1:]
    assert all('.' in token.split('e')[0] for token in row)
    assert [float(token) for token in row] == [value, 0., 0.]


def test_explicit_gaussian_input_requires_terminal_blank_line(tmp_path):
    path = gjf(tmp_path/'input.gjf')
    path.write_text(path.read_text().rstrip('\n') + '\n')
    with pytest.raises(ValueError, match='end with a blank line'):
        helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)


def test_normal_exit_without_frequency_does_not_validate_a_saddle(tmp_path):
    path = gjf(tmp_path/'input.gjf')
    program = tmp_path/'gaussian'
    program.write_text("#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' ' #p M062X/6-31G** Opt=(TS,CalcFC) Freq' ' ----------------' ' SCF Done: E(RM062X) = -76.0 A.U.' ' Normal termination of Gaussian'\n")
    program.chmod(0o755)
    output = tmp_path/'out'
    result = subprocess.run([sys.executable, str(SCRIPTS/'run.py'), '--input-gjf', str(path),
        '--executable', str(program), '--output-dir', str(output), '--threads', '12', '--memory-mb', '4000',
        '--validation', 'saddle'], capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    record = json.loads((output/'result.json').read_text())
    assert record['program_returncode'] == 0
    assert record['execution_status'] == 'succeeded'
    assert record['parsing']['status'] == 'completed'
    assert record['check_status'] == 'not_satisfied'
    assert record['scientific_validation'] == 'not_assessed'
    assert record['checks_passed'] is False
    assert 'stationary point' in record['error']['message']
    assert (output/'input.gjf').read_bytes() == path.read_bytes()


def test_only_earlier_links_can_supply_a_checkpoint(tmp_path):
    first = gjf(tmp_path/'first.gjf').read_text()
    path = gjf(tmp_path/'second.gjf', 'IRC=(Forward,RCFC)')
    second = path.read_text().replace('%chk=ts.chk', '%chk=next.chk\n%oldchk=ts.chk')
    path.write_text(first + '--Link1--\n' + second)
    assert helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)['references'] == []
    path.write_text(second.replace('%chk=next.chk', '%chk=ts.chk'))
    assert helper.inspect_input(path, 'M062X', '6-31G**', 0, 1, 12, 4000)['references'] == ['ts.chk']


def test_input_validation_never_starts_gaussian_with_missing_dependency(tmp_path):
    path = gjf(tmp_path/'input.gjf', 'IRC=(Forward,ReadFC)')
    path.write_text('%oldchk=missing.chk\n'+path.read_text())
    marker = tmp_path/'executed'
    program = tmp_path/'g16'; program.write_text(f'#!/bin/sh\ntouch "{marker}"\n'); program.chmod(0o755)
    from argparse import Namespace
    with pytest.raises(ValueError, match='missing staged'):
        helper.run_input(Namespace(input_gjf=str(path),method='M062X',basis='6-31G**',charge=0,multiplicity=1,
            threads=12,memory_mb=4000,output_dir=str(tmp_path/'out'),executable=str(program),validation='irc'))
    assert not marker.exists()


def test_xyz_shortcut_rejects_ignored_scientific_validation(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPTS/'run.py'), '--xyz', str(tmp_path/'input.xyz'),
        '--task', 'opt', '--validation', 'saddle', '--executable', 'unused',
        '--output-dir', str(tmp_path/'out')], capture_output=True, text=True)
    assert result.returncode == 2
    assert '--validation requires --input-gjf' in result.stderr
    assert 'remove --validation saddle and keep --task opt' in result.stderr


@pytest.mark.parametrize('option', [
    ['--task-validation', 'opt'], ['--task-validation=opt'], ['--validation', 'opt'],
])
def test_preparer_argument_error_is_actionable_and_recoverable(tmp_path, monkeypatch, capsys,
                                                            mock_environment_probe, option):
    from research_agent.application import executors
    config = tmp_path/'gaussian.toml'
    marker = tmp_path/'gaussian-started'
    program = tmp_path/'g16'
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o700)
    config.write_text('[execution]\nschema_version = 2\ndefault_platform = "local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n[execution.platforms.local.python]\nmanager = "conda"\nconda_executable = "/fixture/conda"\nprefix = "/fixture/runner"\nlock_ref = "/fixture/runner.lock"\n[execution.platforms.local.bindings.gaussian]\ncommand = ' + json.dumps(str(program)) + '\n')
    source = tmp_path/'input.xyz'
    source.write_text('3\nfixture\nO 0 0 0\nH 0 0 1\nH 0 1 0\n')
    output = tmp_path/'request.json'
    args = ['--config', str(config), '--platform', 'local', '--executor', 'chemical.gaussian',
            '--version', '1', '--input', f'geometry={source}', '--output', str(output), '--', '--task', 'opt']
    # Exercise the actual CLI entrypoint: rejection occurs before any target probe or calculation.
    rejected = subprocess.run([sys.executable, '-m', executors.__name__, *args, *option],
                              capture_output=True, text=True)
    assert rejected.returncode == 2
    assert 'runner_arguments_invalid' in rejected.stderr
    assert 'keep --task opt' in rejected.stderr
    assert 'Traceback' not in rejected.stderr
    assert rejected.stdout == ''
    assert not output.exists()
    assert not marker.exists()
    # Apply the diagnostic: remove the unsupported option and retain --task opt.
    monkeypatch.setattr(sys, 'argv', [executors.__name__, *args])
    executors.main()
    prepared = json.loads(capsys.readouterr().out)
    assert prepared['request_file'] == str(output)
    assert prepared['request_sha256'] == hashlib.sha256(output.read_bytes()).hexdigest()
    request = json.loads(output.read_text())
    argv = request['metadata']['execution_argv']
    assert argv[argv.index('--task') + 1] == 'opt'
    assert not marker.exists(), 'preparation must not run the scientific executable'


def test_explicit_gjf_task_error_preserves_validation_mode(capsys):
    from research_agent.application import executors
    base, descriptor = executors.registered_executor('chemical.gaussian-input', '1')
    cli = executors._load_cli(base, descriptor)
    args = ['--input-gjf', 'input.gjf', '--executable', 'unused', '--output-dir', 'results']
    with pytest.raises(SystemExit) as rejected:
        cli.parse_arguments([*args, '--task', 'opt'])
    assert rejected.value.code == 2
    assert 'remove --task for explicit GJF and use --validation' in capsys.readouterr().err
    corrected = cli.parse_arguments([*args, '--validation', 'opt'])
    assert corrected.validation == 'opt' and corrected.task is None


def test_prepared_gaussian_request_tracks_checkpoint_and_collection(tmp_path, mock_environment_probe):
    from research_agent.application.executors import prepare
    config = tmp_path/'job.toml'
    config.write_text('[execution]\nschema_version = 2\ndefault_platform = "local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n[execution.platforms.local.python]\nmanager = "conda"\nconda_executable = "/opt/conda/bin/conda"\nprefix = "/opt/runner"\nlock_ref = "/opt/locks/runner.lock"\n[execution.platforms.local.bindings.gaussian]\ncommand = ["/opt/g16"]\n')
    source = gjf(tmp_path/'input.gjf', 'IRC=(Forward,ReadFC)')
    source.write_text('%oldchk=previous.chk\n' + source.read_text())
    checkpoint = tmp_path/'previous.chk'; checkpoint.write_bytes(b'checkpoint version 1')
    def request(collect=()):
        return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.gaussian-input', '1', {'input': source}, ['--validation', 'irc'],
            dependencies=[str(checkpoint)+'=previous.chk'], collect=['results/' + name for name in collect])
    first = request(['irc.chk'])
    assert first == request(['irc.chk'])
    assert any(item['source'] == str(checkpoint) and item['destination'] == 'previous.chk' and len(item['sha256']) == 64 for item in first['inputs'])
    assert any(item['path'] == 'results/irc.chk' and item['required'] for item in first['outputs'])
    assert request()['request_id'] != first['request_id']
    checkpoint.write_bytes(b'checkpoint version 2')
    assert request(['irc.chk'])['request_id'] != first['request_id']


def test_fixed_width_tight_wrap_and_primary_failure(tmp_path):
    from gaussian_io import parse_log, compact_route
    expected = '#p M062X/6-31G** Opt=(TS,CalcFC,NoEigenTest,MaxCycles=200) Freq SCF=Tight Int=UltraFine'
    log = tmp_path/'gaussian.out'
    log.write_text(expected.replace('SCF=Tight', 'SCF=Ti\n ght') + '\n ----------------\n'
                   ' Optimization stopped.\n -- Number of steps exceeded, NStep=114\n'
                   ' Error termination via Lnk1e\n Error: segmentation violation\n')
    summary = parse_log(log, expected_route=expected)['summary']
    assert summary['route_expectation']['matched']
    assert summary['primary_failure']['kind'] == 'optimization_limit'
    assert any(d['kind']=='signal' for d in summary['diagnostics'])
    assert compact_route(expected) != compact_route(expected.replace('SCF=Tight','SCF=Loose'))


@pytest.mark.parametrize('target', ['route', 'title'])
def test_reject_coordinate_in_route_or_title_before_dispatch(tmp_path, target):
    path = gjf(tmp_path/'input.gjf')
    old = ' Freq\n\n' if target == 'route' else 'fixture\n\n'
    path.write_text(path.read_text().replace(old, old[:-1] + 'H 2.45 2.00 -0.64\n\n'))
    with pytest.raises(ValueError, match='coordinate record in route/title'):
        helper.inspect_input(path, 'M062X','6-31G**',0,1,12,4000)


@pytest.mark.parametrize('size', ['0.5', '0', '-0.5'])
def test_invalid_irc_stepsize_rejected_before_launch(tmp_path, size):
    from input_job import inspect_input
    source = gjf(tmp_path / 'input.gjf', f'IRC=(Forward,CalcFC,StepSize={size})')
    with pytest.raises(ValueError, match='StepSize must be a nonzero integer'):
        inspect_input(source, 'M062X', '6-31G**', 0, 1, 12, 4000)


def test_failed_irc_preserves_accepted_points_and_original_origin(tmp_path):
    import shlex
    from tests.unit.test_chemical_path_execution import orientation
    source = gjf(tmp_path / 'input.gjf', 'IRC=(Forward,CalcFC,MaxPoints=20)')
    start = [('O', 0., 0., 0.), ('H', 0., 0., 1.), ('H', 0., 1., 0.)]
    trial = [('O', 0., 0., 0.), ('H', 0., 0., 1.1), ('H', 0., 1., 0.)]
    text = '#p M062X/6-31G** IRC=(Forward,CalcFC,MaxPoints=20)\n ----\n' + orientation(start)
    text += ' Point Number 1 in FORWARD path direction\n' + orientation(trial)
    for i in [1, 2]:
        text += f' SCF Done: E(RM062X) = {-76.0-i*.01} A.U.\n Point Number: {i} Path Number: 1\n CURRENT STRUCTURE\n'
        text += ' 1 8 0.0 0.0 0.0\n 2 1 0.0 0.0 1.1\n 3 1 0.0 1.0 0.0\n'
        text += f' NET REACTION COORDINATE UP TO THIS POINT = {i}.0\n'
    text += ' Maximum number of corrector steps exceeded\n Error termination via Lnk1e\n'
    log = tmp_path / 'fixture.out'; log.write_text(text)
    program = tmp_path / 'solver'
    program.write_text('#!/bin/sh\ncat >/dev/null\ncat ' + shlex.quote(str(log)) + '\nexit 1\n')
    program.chmod(0o700)
    out = tmp_path / 'out'
    completed = subprocess.run([sys.executable, str(SCRIPTS / 'run.py'), '--input-gjf', str(source),
        '--executable', str(program), '--output-dir', str(out), '--validation', 'irc',
        '--threads', '12', '--memory-mb', '4000'], capture_output=True, text=True)
    assert completed.returncode == 1
    result = json.loads((out / 'result.json').read_text())
    assert result['execution_status'] == 'failed' and not result['checks_passed']
    assert result['irc']['point_count'] == 2
    assert result['irc']['origin_atoms'] == [list(a) for a in start]
    assert len(json.loads((out / 'irc_path_points.json').read_text())['points']) == 2
    assert (out / 'gaussian_endpoint.xyz').is_file()


@pytest.mark.parametrize('code', [0, 7])
def test_raw_gaussian_preserves_native_exit_and_unparsed_output(tmp_path, code):
    source = gjf(tmp_path / 'input.gjf')
    program = tmp_path / 'g16'
    program.write_text(f'#!/bin/sh\necho "unrecognized output"\nexit {code}\n')
    program.chmod(0o700)
    out = tmp_path / 'results'
    run = subprocess.run([sys.executable, str(SCRIPTS / 'raw.py'), '--input-gjf', str(source),
                          '--executable', str(program), '--output-dir', str(out),
                          '--threads', '12', '--memory-mb', '4000'])
    report = json.loads((out / 'result.json').read_text())
    assert run.returncode == report['program_returncode'] == code
    assert report['execution_status'] == ('failed' if code else 'succeeded')
    assert report['parsing']['status'] == 'not_run'
    assert (out / 'gaussian.out').read_text() == 'unrecognized output\n'


def test_unsafe_ts_seed_recommends_reconstruction(tmp_path):
    path = gjf(tmp_path / "clash.gjf")
    path.write_text(path.read_text().replace("H 0 0 1", "H 0 0 0.1"))
    with pytest.raises(ValueError, match="catastrophic_overlap.*llm_ts_construction"):
        helper.inspect_input(path, "M062X", "6-31G**", 0, 1, 12, 4000)
