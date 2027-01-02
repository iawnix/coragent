"""Per-job allocation travels from preparation to the scheduler and program."""

from tests.support.platforms import execution_config
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tomllib
import subprocess
import sys

import pytest

from research_agent.application.api import execute
from research_agent.application.executors import prepare, prepare_script
from research_agent.application.execution_environment import check_binding, check_configuration
from research_agent.application.execution_resources import check_staged_files
from research_agent.jobs.config_contract import load_job_config
from coragent_packaging.installer.install_wizard import _job_config_bytes
from tests.unit.test_external_jobs import queue, tasks, finish
from tests.unit.test_job_recovery import workspace


def configured(tmp_path, *, external=None):
    path = Path(os.environ['CORAGENT_JOB_CONFIG'])
    source = tomllib.loads(path.read_text())['execution']['platforms']['local']
    python = source['bindings']['validation']['python']
    program = tmp_path / 'g16'
    program.write_text('#!/bin/sh\ncat > observed.gjf\nprintf "%s" "$OMP_NUM_THREADS" > observed.threads\n'
                       "printf '%s\\n' ' #p M062X/6-31G** SP SCF=Tight Int=UltraFine' ' ----------------' "
                       "' SCF Done: E(RM062X) = -76.0 A.U.' ' Normal termination of Gaussian'\n")
    program.chmod(0o700)
    target = {**(external or {'handler': ['qrun', 'handler'], 'executor': 'qrun', 'transport': 'local', 'work_root': '/fixture/qrun/jobs'}),
              'python': python, 'submission': {'resources': {'cpus': 4, 'memory_mb': 4096}},
              'bindings': {key: {'command': str(program)} for key in ('gaussian', 'xtb', 'crest', 'path_gaussian', 'path_xtb')},
              }
    target['bindings'].update(pyscf={}, validation={}, structure={})
    path.write_bytes(_job_config_bytes({'execution': execution_config('local', {'local': target})}))
    return path


@pytest.mark.parametrize("binding", ["local", {"environment": "local"}, {"environment": [], "backend": "b", "runtime": "native"}])
def test_malformed_prepared_binding_fails_before_configuration_lookup(binding):
    with pytest.raises(ValueError, match="execution_binding_invalid"):
        check_configuration({"metadata": {"execution_binding": binding}})


def geometry(tmp_path):
    path = tmp_path / 'water.xyz'
    path.write_text('3\nwater\nO 0.0 0.0 0.0\nH 0.0 0.0 1.0\nH 0.0 1.0 0.0\n')
    return path


def gaussian(config, tmp_path, **kw):
    return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.gaussian', '1', {'geometry': geometry(tmp_path)}, ['--task', 'sp'], **kw)


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.skipif(importlib.util.find_spec('numpy') is None, reason='fixture environment lacks NumPy for Gaussian execution')
def test_explicit_allocation_reaches_tri_and_gaussian_without_changing_defaults(tmp_path, queue):
    target, state = queue
    config = configured(tmp_path, external=target)
    root = tmp_path / 'work'
    workspace(root)
    prepared = gaussian(config, root, submission={'resources': {'cpus': 12, 'memory_mb': 16384, 'walltime': '00:10:00'}})
    path = root / 'request.json'
    path.write_text(json.dumps(prepared))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    receipt = execute('job_start', root, {'request_file': str(path), 'request_sha256': digest})
    try:
        arguments = tasks(state)[0]['arguments']
        assert arguments[arguments.index('--cpu') + 1] == '12'
        assert arguments[arguments.index('--mem') + 1] == '16384M'
        assert arguments[arguments.index('--timeout') + 1] == '600'
        finish(state)
        result = execute('job_collect', root, {'job_id': receipt['job_id']})
        assert result['status']['state'] == 'succeeded', (Path(receipt['cwd']) / 'logs/stderr.log').read_text()
        output = Path(receipt['cwd']) / 'results/sp'
        assert (output / 'observed.threads').read_text() == '12'
        assert '%nprocshared=12' in (output / 'observed.gjf').read_text().lower()
        assert '%mem=14745MB' in (output / 'observed.gjf').read_text()
        spec = json.loads((Path(receipt['cwd']) / 'spec.json').read_text())
        assert spec['metadata']['resources']['cpus'] == 12
        assert load_job_config(config)['targets']['local/main']['submission']['resources']['cpus'] == 4
        # Neither changing an existing file nor attaching an override can reuse its digest.
        prepared['metadata']['resources']['cpus'] = 16
        path.write_text(json.dumps(prepared))
        with pytest.raises(ValueError, match='prepared_request_changed'):
            execute('job_start', root, {'request_file': str(path), 'request_sha256': digest})
        with pytest.raises(ValueError, match='prepared_override_forbidden'):
            execute('job_start', root, {'request_file': str(path), 'request_sha256': digest,
                                       'submission': {'resources': {'cpus': 16}}})
    finally:
        execute('job_cancel', root, {'job_id': receipt['job_id']})


@pytest.mark.usefixtures("execution_target_fixture")
def test_default_backend_and_partial_job_resources_share_one_resolver(tmp_path, mock_environment_probe):
    config = configured(tmp_path)
    with config.open('a') as stream:
        stream.write('\n[execution.platforms.local.bindings.gaussian.submission.resources]\ncpus=6\n')
    normal = gaussian(config, tmp_path)
    override = gaussian(config, tmp_path, submission={'resources': {'cpus': 12}})
    assert normal['metadata']['resources'] == {'cpus': 6, 'memory_mb': 4096}
    assert override['metadata']['resources'] == {'cpus': 12, 'memory_mb': 4096}
    assert normal['work_id'] != override['work_id']
    assert normal['request_id'] != override['request_id']
    check_binding(override, probe=False)
    # Default changes still invalidate prepared configuration evidence.
    config.write_text(config.read_text().replace('cpus=6', 'cpus=8'))
    with pytest.raises(ValueError, match='execution_binding_changed'):
        check_configuration(override)


def test_staged_file_check_rejects_malformed_inputs():
    with pytest.raises(ValueError, match='executor_inputs_invalid'):
        check_staged_files({'required_input_files': ['input.txt']}, ['input.txt'])


def test_staged_file_check_matches_copytree_ignore_for_pyc_path_segments(tmp_path):
    source = tmp_path / 'bundle'
    ignored = source / 'pkg.pyc'
    ignored.mkdir(parents=True)
    (ignored / 'input.txt').write_text('ignored')
    with pytest.raises(ValueError, match='executor_dependency_missing'):
        check_staged_files(
            {'required_input_files': ['bundle/pkg.pyc/input.txt']},
            [{'destination': 'bundle', 'source': str(source)}],
        )


@pytest.mark.usefixtures("execution_target_fixture")
def test_script_resources_are_pinned_without_claiming_internal_parallelism(tmp_path):
    config = configured(tmp_path)
    script = tmp_path / 'analysis.py'
    script.write_text('print("analysis")\n')
    prepared = prepare_script(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'validation', script, submission={'resources': {'cpus': 12}})
    assert prepared['metadata']['resources'] == {'cpus': 12, 'memory_mb': 4096}
    assert prepared['metadata']['program_resources']['status'] == 'unverified'
    check_binding(prepared, probe=False)
    prepared = json.loads(json.dumps(prepared))  # Match a reviewed request read back from disk.
    prepared['metadata']['resources']['cpus'] = 16
    with pytest.raises(ValueError, match='execution_binding_submission_mismatch'):
        check_configuration(prepared)


@pytest.mark.usefixtures("execution_target_fixture")
def test_target_activation_cannot_restore_stale_thread_defaults(tmp_path):
    from tests.unit.test_execution_environment import stage, run_guard
    config = configured(tmp_path)
    conda = Path(load_job_config(config)['targets']['local/main']['python']['conda_executable'])
    conda.write_text(conda.read_text().replace('else shift 5;',
        'else export OMP_NUM_THREADS=2 CORAGENT_JOB_CPUS=2 CORAGENT_JOB_MEMORY_MB=256; shift 5;'))
    script = tmp_path / 'analysis.py'
    variables = ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'CORAGENT_JOB_CPUS', 'CORAGENT_JOB_MEMORY_MB')
    script.write_text('import os, json\nprint(json.dumps([os.environ.get(k) for k in ' + repr(variables) + ']))\n')
    prepared = prepare_script(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'validation', script, submission={'resources': {'cpus': 12, 'memory_mb': 16384}})
    result = run_guard(stage(tmp_path, prepared), prepared['command'])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ['12', '12', '12', '12', '16384']


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('executor', ['chemical.gaussian', 'chemical.cf22d', 'chemical.crest', 'chemical.xtb'])
def test_shortcut_program_threads_follow_job_allocation(tmp_path, mock_environment_probe, executor):
    config = configured(tmp_path)
    inputs = {'material': geometry(tmp_path)} if executor == 'chemical.crest' else {'geometry': geometry(tmp_path)}
    arguments = [] if executor == 'chemical.crest' else ['--task', 'sp']
    prepared = prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, executor, '1', inputs, arguments, submission={'resources': {'cpus': 12}})
    check_binding(prepared, probe=False)
    assert prepared['metadata']['program_resources']['threads'] == 12
    if executor != 'chemical.xtb':
        argv = prepared['metadata']['execution_argv']
        assert argv[argv.index('--threads') + 1] == '12'


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('executor, checks', [('chemical.gaussian-input', ['--validation', 'irc']),
                                             ('chemical.gaussian-raw', [])])
def test_gaussian_checkpoint_must_reach_its_declared_path(tmp_path, monkeypatch, mock_environment_probe, executor, checks):
    from research_agent.jobs.config_contract import resolve_selection

    config = configured(tmp_path)
    workspace(tmp_path)
    identifier = execute('artifact_create', tmp_path, {'name': 'ts.chk', 'content': 'fixture'})['artifact_id']
    selection = resolve_selection(load_job_config(config), {'platform': 'local', 'scheduler_entry': 'main'})
    context = {'workspace_root': str(tmp_path), 'selection': selection,
               'item': {'id': 'irc', 'work_id': 'irc', 'backend': 'gaussian',
                        'resources': {'cpus': 2, 'memory_mb': 2048}, 'input_artifact_ids': [identifier]}}
    monkeypatch.setenv('CORAGENT_TASK_EXECUTION', json.dumps(context))
    source = tmp_path / 'input.gjf'
    source.write_text('%oldchk=ts.chk\n%chk=forward.chk\n%nprocshared=2\n%mem=1GB\n'
                      '#p HF/sto-3g IRC=(Forward,LQA,RCFC) Geom=AllCheck Guess=Read\n\n')
    checkpoint = tmp_path / 'artifacts' / identifier / 'payload'
    (tmp_path / 'ts.chk').write_bytes(checkpoint.read_bytes())

    def build(destination=None):
        return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'},
                       executor, '1', {'input': source},
                       ['--method', 'HF', '--basis', 'sto-3g', *checks],
                       input_artifact_ids=[identifier],
                       dependencies=[f'{checkpoint}={destination}'] if destination else [])

    # Neither a sibling file on the submitter nor identical bytes under an
    # Artifact path satisfy %oldchk on the compute host.
    for destination in (None, 'wrong.chk'):
        with pytest.raises(ValueError, match='ts.chk') as failure:
            build(destination)
        assert failure.value.code == 'executor_dependency_missing'
        assert failure.value.details['missing_destinations'] == ['ts.chk']
        assert '--dependency' in str(failure.value)
    request = build('ts.chk')
    assert {row['destination'] for row in request['inputs'] if row['source'] == str(checkpoint)} == {
        f'inputs/artifacts/{identifier}/payload', 'ts.chk'}
    check_binding(request, probe=False)
    request['inputs'] = [row for row in request['inputs'] if row['destination'] != 'ts.chk']
    with pytest.raises(ValueError, match='executor_dependency_missing'):
        check_binding(request, probe=False)


@pytest.mark.usefixtures("execution_target_fixture")
def test_staged_directory_can_supply_a_gaussian_include(tmp_path, mock_environment_probe):
    config = configured(tmp_path)
    source = tmp_path / 'input.gjf'
    source.write_text('%nprocshared=2\n%mem=1GB\n#p HF/sto-3g SP\n\nfixture\n\n0 1\n@data/atoms.xyz\n\n')
    directory = tmp_path / 'bundle'
    directory.mkdir()

    def build():
        return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'},
                       'chemical.gaussian-input', '1', {'input': source},
                       ['--method', 'HF', '--basis', 'sto-3g'], dependencies=[f'{directory}=data'])

    with pytest.raises(ValueError, match='data/atoms.xyz'):
        build()
    (directory / 'atoms.xyz').write_text('H 0 0 0\nH 0 0 0.74\n')
    check_binding(build(), probe=False)


@pytest.mark.usefixtures("execution_target_fixture")
def test_explicit_gaussian_input_drives_allocation_and_is_not_rewritten(tmp_path, mock_environment_probe):
    config = configured(tmp_path)
    source = tmp_path / 'input.gjf'
    source.write_text('%nprocshared=12\n%mem=8GB\n#p HF/sto-3g SP\n\nwater\n\n0 1\nO 0.0 0.0 0.0\nH 0.0 0.0 1.0\nH 0.0 1.0 0.0\n\n')
    before = source.read_bytes()
    def build(**kw):
        return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.gaussian-input', '1', {'input': source},
                       ['--method', 'HF', '--basis', 'sto-3g'], **kw)
    request = build()
    assert request['metadata']['resources'] == {'cpus': 12, 'memory_mb': 9103}
    assert request['metadata']['program_resources']['program_memory_mb'] == 8192
    check_binding(request, probe=False)
    with pytest.raises(ValueError, match='job_resource_conflict'):
        build(submission={'resources': {'cpus': 4}})
    explicit = build(submission={'resources': {'memory_mb': 8192}})
    assert explicit['metadata']['program_resources']['overhead_budget_mb'] == 0
    assert explicit['metadata']['program_resources']['memory_policy'] == 'program_memory_within_job_allocation'
    with pytest.raises(ValueError, match='exceeds total job memory'):
        build(submission={'resources': {'memory_mb': 8191}})
    assert source.read_bytes() == before


def explicit_gaussian_input(path, *, route='SP', body=None):
    body = body or 'water\n\n0 1\nO 0.0 0.0 0.0\nH 0.0 0.0 1.0\nH 0.0 1.0 0.0\n\n'
    path.write_text('%nprocshared=12\n%mem=4000MB\n#p M062X/6-31G** ' + route + '\n\n' + body)
    return path


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('route,body,expected', [
    ('Opt=QST2', 'reactant\n\n0 1\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n\n'
                 '0 1\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n\n', 'QST2 requires'),
    ('Opt=TS', 'collision\n\n0 1\nH 0.0 0.0 0.0\nH 0.112 0.0 0.0\n\n', 'geometry safety failed'),
    ('IRC=(Forward,StepSize=0.5)', None, 'StepSize must be a nonzero integer'),
])
def test_explicit_gaussian_bad_input_fails_before_environment_probe(tmp_path, monkeypatch, route, body, expected):
    config = configured(tmp_path)
    source = explicit_gaussian_input(tmp_path / 'input.gjf', route=route, body=body)
    monkeypatch.setattr('research_agent.application.executors.probe_binding',
                        lambda *args: pytest.fail('invalid input must fail before environment probing'))
    with pytest.raises(ValueError, match=expected):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.gaussian-input', '1', {'input': source})


def test_explicit_gaussian_preparation_is_stdlib_only_and_matches_runner_check(tmp_path):
    root = Path(__file__).resolve().parents[2]
    source = explicit_gaussian_input(tmp_path / 'input.gjf')
    contract = root / 'packs/chemical/_shared/job_resources.py'
    program = '''import importlib.util, json, sys
from pathlib import Path
def load(path):
    spec = importlib.util.spec_from_file_location('isolated_contract', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
search_path = list(sys.path)
contract = load(Path(sys.argv[1]))
descriptor = {'id': 'chemical.gaussian-input', 'backend': 'gaussian', 'cli': 'scripts/gaussian/cli.py'}
arguments, report = contract.prepare(descriptor, [], {'input': Path(sys.argv[2])}, {'cpus': 12, 'memory_mb': 4445})
checked = load(Path(sys.argv[1]).with_name('gaussian_input.py'))
assert report['input_validation'] == checked.inspect_input(sys.argv[2], 'M062X', '6-31G**', 0, 1, 12, 4000)
assert sys.path == search_path
assert not {'numpy', 'cclib', 'science', 'input_job', 'gaussian_input', 'geometry_safety', 'gaussian_input_contract', 'gaussian_geometry_safety', 'isolated_contract'} & sys.modules.keys()
print(json.dumps(report))
'''
    completed = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', program, str(contract), str(source)],
                               capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)['input_validation']['geometry_safety']['status'] == 'passed'


@pytest.mark.usefixtures("execution_target_fixture")
def test_explicit_gaussian_preparation_and_submission_recheck_current_bytes(tmp_path, mock_environment_probe):
    config = configured(tmp_path)
    source = explicit_gaussian_input(tmp_path / 'input.gjf')
    def request():
        return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.gaussian-input', '1', {'input': source})
    prepared = request()
    check_binding(prepared, probe=False)
    assert prepared['metadata']['program_resources']['input_validation']['geometry_safety']['status'] == 'passed'
    source.write_text(source.read_text().replace('H 0.0 0.0 1.0', 'H 0.0 0.0 0.1'))
    with pytest.raises(ValueError, match='prepared_input_changed'):
        check_binding(prepared, probe=False)
    with pytest.raises(ValueError, match='geometry safety failed'):
        request()
    explicit_gaussian_input(source)
    prepared['metadata']['program_resources']['input_validation']['geometry_safety']['status'] = 'not_assessed'
    with pytest.raises(ValueError, match='execution_program_resources_mismatch'):
        check_binding(prepared, probe=False)


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('arguments,submission', [
    (['--threads', '8'], {'resources': {'cpus': 12}}),
    (['--memory-mb', '8192'], {'resources': {'memory_mb': 8191}}),
])
def test_conflicting_scientific_flags_fail_before_probe(tmp_path, monkeypatch, arguments, submission):
    config = configured(tmp_path)
    monkeypatch.setattr('research_agent.application.executors.probe_binding', lambda *a: pytest.fail('conflict must fail before probe'))
    with pytest.raises(ValueError, match='job_resource_conflict'):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.gaussian', '1', {'geometry': geometry(tmp_path)},
                ['--task', 'sp', *arguments], submission=submission)


def path_request(operation):
    ids = ['H1', 'H2']
    def material(distance):
        return {'schema_version': 'chemical-material/1', 'charge': 0, 'multiplicity': 1,
                'electronic_state': {'kind': 'ground'}, 'geometry': {'unit': 'angstrom'},
                'arrangement': 'unspecified', 'fragments': {'groups': None, 'source': 'unknown'},
                'atom_order': {'schema_version': 'chemical-material-order/1', 'index_base': 0,
                               'input_atom_ids': ids, 'output_atom_ids': ids,
                               'new_to_old': [0, 1], 'old_to_new': [0, 1]},
                'atoms': [{'atom_id': atom, 'input_index': i, 'element': 'H',
                           'coordinates': [i * distance, 0., 0.]} for i, atom in enumerate(ids)]}

    settings = {'threads': 12, 'method': 'gfn2', 'solvent': None, 'solvent_model': 'gas', 'timeout_seconds': 60}
    if 'gaussian' in operation or operation == 'qst-prepare':
        settings.update(memory_mb=8000, method='HF', basis='STO-3G')
    if operation.startswith('scan-'):
        return {'schema_version': 'chemical-scan-input/1', 'material': material(1.), 'settings': settings,
                'axes': [{'kind': 'distance', 'atoms': ids.copy(), 'unit': 'angstrom',
                          'values': [1., 1.5], 'tolerance': .01}]}
    if operation.startswith('neb-') or operation == 'qst-prepare':
        spec = {'reactant': material(1.), 'product': material(2.), 'mapping': [[a, a] for a in ids],
                'settings': settings}
        if operation == 'qst-prepare':
            return {**spec, 'schema_version': 'chemical-qst-input/1'}
        return {**spec, 'schema_version': 'chemical-neb-input/2', 'image_count': 9}
    return {'settings': settings, 'image_count': 9}


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('operation,version', [('scan-xtb', '1'), ('neb-gaussian', '2'), ('electronic-gaussian', '1'), ('mecp-gaussian', '1')])
def test_serial_path_resources_use_per_process_settings_not_image_count(tmp_path, mock_environment_probe, operation, version):
    config = configured(tmp_path)
    source = tmp_path / 'input.json'
    source.write_text(json.dumps(path_request(operation)))
    prepared = prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.' + operation, version, {'input': source})
    assert prepared['metadata']['resources']['cpus'] == 12
    assert prepared['metadata']['program_resources']['concurrent_processes'] == 1
    if operation.startswith(('scan-', 'neb-')):
        assert prepared['metadata']['program_resources']['input_validation']['atom_count'] == 2
    check_binding(prepared, probe=False)
    with pytest.raises(ValueError, match='job_resource_conflict'):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.' + operation, version, {'input': source}, submission={'resources': {'cpus': 4}})


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('operation,version,field', [
    ('scan-xtb', '1', 'arrangement'), ('scan-gaussian', '1', 'axes'),
    ('neb-xtb', '2', 'fragments'), ('neb-gaussian', '2', 'mapping'),
    ('qst-prepare', '1', 'mapping'), ('qst-prepare', '1', 'guess_mapping'),
])
def test_path_preflight_rejects_invalid_handoffs_before_probe(tmp_path, monkeypatch, operation, version, field):
    config = configured(tmp_path)
    monkeypatch.setattr('research_agent.application.executors.probe_binding', lambda *a: pytest.fail('unexpected probe'))
    spec = path_request(operation)
    if field == 'guess_mapping':
        spec['guess'] = spec['reactant']
    elif field == 'mapping':
        spec['mapping'][1] = spec['mapping'][0]
    elif field == 'axes':
        spec['axes'][0]['atoms'][1] = 'unknown'
    else:
        del spec['material' if 'material' in spec else 'reactant'][field]
    source = tmp_path / 'input.json'
    source.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match=field):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.' + operation, version, {'input': source})


@pytest.mark.usefixtures("execution_target_fixture")
def test_binding_thread_override_allows_bounded_undersubscription_and_rejects_oversubscription(tmp_path, mock_environment_probe):
    config = configured(tmp_path)
    base_text = config.read_text()

    # Bounded thread override (e.g. MPI+OpenMP or GPU DataLoader) is allowed and preserved.
    config.write_text(base_text + '\n[execution.platforms.local.bindings.gaussian.environment]\nOMP_NUM_THREADS="2"\n')
    prepared = gaussian(config, tmp_path, submission={'resources': {'cpus': 12}})
    assert 'export OMP_NUM_THREADS=2\n' in prepared['command'][2]
    assert 'export CORAGENT_JOB_CPUS=12\n' in prepared['command'][2]
    check_binding(prepared, probe=False)

    # Oversubscribing OMP_NUM_THREADS beyond allocated CPUs is rejected.
    config.write_text(base_text + '\n[execution.platforms.local.bindings.gaussian.environment]\nOMP_NUM_THREADS="24"\n')
    with pytest.raises(ValueError, match='job_resource_conflict: OMP_NUM_THREADS'):
        gaussian(config, tmp_path, submission={'resources': {'cpus': 12}})

    # Overriding runtime allocation identity CORAGENT_JOB_CPUS is always rejected.
    config.write_text(base_text + '\n[execution.platforms.local.bindings.gaussian.environment]\nCORAGENT_JOB_CPUS="4"\n')
    with pytest.raises(ValueError, match='job_resource_conflict: CORAGENT_JOB_CPUS'):
        gaussian(config, tmp_path, submission={'resources': {'cpus': 12}})


@pytest.mark.usefixtures("execution_target_fixture")
def test_input_changes_and_program_argument_tampering_are_rechecked(tmp_path, mock_environment_probe):
    from research_agent.jobs.environment import guarded_command
    config = configured(tmp_path)
    prepared = gaussian(config, tmp_path, submission={'resources': {'cpus': 12}})
    metadata = prepared['metadata']
    argv = metadata['execution_argv']
    argv[argv.index('--threads') + 1] = '4'
    prepared['command'], _ = guarded_command(metadata['execution_binding'], argv, metadata['execution_environment'],
                                            module_paths=metadata['module_paths'])
    with pytest.raises(ValueError, match='job_resource_conflict'):
        check_binding(prepared, probe=False)
    geometry(tmp_path).write_text('edited input')
    with pytest.raises(ValueError, match='prepared_input_changed'):
        check_binding(prepared, probe=False)


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.skipif(importlib.util.find_spec('numpy') is None, reason='fixture environment lacks NumPy for Gaussian binding probe')
def test_preparer_cli_has_a_single_job_resource_entry_point(tmp_path):
    config = configured(tmp_path)
    path = tmp_path / 'request.json'
    result = subprocess.run([sys.executable, '-m', 'research_agent.application.executors',
        '--config', str(config), '--platform', 'local', '--executor', 'chemical.gaussian', '--version', '1',
        '--input', 'geometry=' + str(geometry(tmp_path)), '--cpus', '12', '--job-memory-mb', '16384',
        '--walltime', '01:00:00', '--output', str(path), '--', '--task', 'sp'], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    prepared = json.loads(path.read_text())
    assert prepared['metadata']['resources'] == {'cpus': 12, 'memory_mb': 16384, 'walltime': '01:00:00'}
    assert prepared['metadata']['program_resources']['threads'] == 12
    assert json.loads(result.stdout)['request_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.usefixtures("execution_target_fixture")
def test_raw_job_uses_the_same_public_submission_field(tmp_path, queue):
    target, state = queue
    configured(tmp_path, external=target)
    root = tmp_path / 'work'
    workspace(root)
    receipt = execute('job_start', root, {'request_id': 'resource-test', 'command': ['/bin/true'],
        'submission': {'resources': {'cpus': 12, 'memory_mb': 8192}}})
    try:
        args = tasks(state)[0]['arguments']
        assert args[args.index('--cpu') + 1] == '12'
        finish(state)
        assert execute('job_status', root, {'job_id': receipt['job_id']})['state'] == 'succeeded'
    finally:
        execute('job_cancel', root, {'job_id': receipt['job_id']})


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('resource', [{'cpus': 0}, {'cpus': True}, {'memory_mb': -1}, {'gpus': 0}, {'select': '1:ncpus=4'}, {'walltime': '00:00:00'}])
def test_invalid_or_unsupported_job_resources_fail_during_preparation(tmp_path, resource):
    config = configured(tmp_path)
    with pytest.raises(ValueError):
        gaussian(config, tmp_path, submission={'resources': resource})


@pytest.mark.usefixtures("execution_target_fixture")
def test_gaussian_raw_collection_can_be_reparsed_without_gaussian(tmp_path, queue, monkeypatch):
    from research_agent.artifacts.registry import read_manifest
    from research_agent.jobs.config_contract import resolve_selection
    from tests.unit.test_gaussian_explicit_input import gjf

    target, state = queue
    config = configured(tmp_path, external=target)
    root = tmp_path / 'work'
    workspace(root)
    (state / 'auto-run').touch()
    placement = {'platform': 'local', 'scheduler_entry': 'main'}
    selection = resolve_selection(load_job_config(config), placement)
    monkeypatch.setenv('CORAGENT_TASK_EXECUTION', json.dumps({'workspace_root': str(root), 'selection': selection}))

    def submit(request):
        path = root / 'request.json'
        path.write_text(json.dumps(request))
        receipt = execute('job_start', root, {'request_file': str(path),
                                              'request_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        collected = execute('job_collect', root, {'job_id': receipt['job_id']})
        output = Path(collected['output_dir']) / 'results'
        return collected, json.loads((output / 'result.json').read_text())

    source = gjf(root / 'input.gjf', 'SP SCF=Tight Int=UltraFine')
    raw, report = submit(prepare(config, placement, 'chemical.gaussian-raw', '1', {'input': source}))
    assert report['input_sha256'] == 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest()
    assert raw['status']['state'] == report['execution_status'] == 'succeeded'
    assert report['parsing']['status'] == 'not_run' and report['check_status'] == 'not_assessed'
    assert report['normal_termination'] is None and 'checks_passed' not in report
    index = json.loads(Path(raw['artifact_index']).read_text())
    assert not any(row['path'].endswith('parsed.json') for row in index)
    log = next(row for row in index if row['path'] == 'results/gaussian.out')
    local = Path(raw['output_dir']) / log['path']
    assert 'sha256:' + hashlib.sha256(local.read_bytes()).hexdigest() == log['sha256']
    local.write_text('mutated local copy')
    (tmp_path / 'g16').unlink()

    def analyze(args):
        request = prepare(config, placement, 'chemical.gaussian-parse', '1', {'log': log['artifact_id']}, args)
        assert request['input_artifact_ids'] == [log['artifact_id']]
        return submit(request)

    failed, error = analyze(['--section-index', '99'])
    assert failed['status']['state'] == 'failed' and error['parsing']['status'] == 'failed'
    assert 'out of range' in error['parsing']['message']
    parsed, analysis = analyze(['--section-index', '0'])
    assert parsed['status']['state'] == 'succeeded' and analysis['parsing']['status'] == 'completed'
    assert analysis['source_sha256'] == error['source_sha256'] == log['sha256']
    assert analysis['summary']['electronic_energy_hartree'] == -76.0
    assert analysis['scientific_validation'] == 'not_assessed'
    files = json.loads(Path(parsed['artifact_index']).read_text())
    output = next(row for row in files if row['path'] == 'results/parsed.json')
    assert read_manifest(root, output['artifact_id'])['input_artifact_ids'] == [log['artifact_id']]
