"""Behavioral regression coverage for the executable scientific Skills."""
from pathlib import Path
import hashlib
import json
import importlib.util
import subprocess
import sys
import os
import pytest

SKILLS=Path(__file__).resolve().parents[2]/'packs/chemical'


def test_xtb_failure_does_not_start_single_point(tmp_path):
    xyz=tmp_path/'water.xyz';xyz.write_text('3\nwater\nO 0 0 0\nH 0 0 1\nH 0 1 0\n')
    fake=tmp_path/'xtb'
    fake.write_text('#!/bin/sh\nprintf "Hamiltonian GFN2-xTB\\nconvergence criteria satisfied after 3 iterations\\n| TOTAL ENERGY -5.0 Eh\\n* finished run on today\\n"\ncp input.xyz xtbopt.xyz\n')
    fake.chmod(0o755)
    out=tmp_path/'out'
    run=subprocess.run([sys.executable,str(SKILLS/'scripts/xtb/run.py'),'--xyz',str(xyz),'--executable',str(fake),'--task','opt-sp','--output-dir',str(out)],capture_output=True,text=True)
    assert run.returncode==1
    assert 'optimization did not converge' in run.stderr
    assert not (out/'sp').exists()
    assert json.loads((out/'result.json').read_text())['checks_passed'] is False


@pytest.mark.parametrize('skill',['cf22d','xtb','gaussian'])
def test_installed_skill_entrypoint_does_not_import_host_or_provider(skill,tmp_path):
    if skill == 'gaussian' and importlib.util.find_spec('numpy') is None:
        pytest.skip('fixture environment lacks NumPy for Gaussian parser')
    import shutil
    installed=tmp_path/'skills'
    shutil.copytree(SKILLS/'scripts'/skill,installed/'scripts'/skill)
    shutil.copytree(SKILLS/'_shared',installed/'_shared')
    run=subprocess.run([sys.executable,str(installed/'scripts'/skill/'run.py'),'--help'],cwd=tmp_path,env={**os.environ,'PYTHONPATH':''},capture_output=True,text=True)
    assert run.returncode==0,run.stderr
    assert '--task' in run.stdout


def test_cf22d_rejects_method_substitution_before_calculation(tmp_path):
    xyz=tmp_path/'water.xyz';xyz.write_text('1\natom\nH 0 0 0\n')
    run=subprocess.run([sys.executable,str(SKILLS/'scripts/cf22d/run.py'),'--xyz',str(xyz),'--xc','RHF','--task','sp','--output-dir',str(tmp_path/'out')],capture_output=True,text=True)
    assert run.returncode==2
    assert 'only permits xc=CF22D' in run.stderr
    assert not (tmp_path/'out').exists()


def test_pyscf_entrypoint_requires_explicit_xc_and_supports_general_functionals(tmp_path):
    import shutil
    from types import SimpleNamespace

    installed = tmp_path / 'skills'
    shutil.copytree(SKILLS / 'scripts' / 'pyscf', installed / 'scripts' / 'pyscf')
    shutil.copytree(SKILLS / 'scripts' / 'cf22d', installed / 'scripts' / 'cf22d')
    shutil.copytree(SKILLS / '_shared', installed / '_shared')

    help_run = subprocess.run(
        [sys.executable, str(installed / 'scripts/pyscf/run.py'), '--help'],
        cwd=tmp_path, env={**os.environ, 'PYTHONPATH': ''}, capture_output=True, text=True,
    )
    assert help_run.returncode == 0, help_run.stderr
    assert '--xc' in help_run.stdout and '--density-fit' in help_run.stdout and '--disp' in help_run.stdout

    xyz = tmp_path / 'h2.xyz'
    xyz.write_text('2\nh2\nH 0 0 0\nH 0 0 0.74\n')
    missing_xc = subprocess.run(
        [sys.executable, str(installed / 'scripts/pyscf/run.py'), '--xyz', str(xyz), '--task', 'sp', '--output-dir', str(tmp_path / 'out')],
        cwd=tmp_path, env={**os.environ, 'PYTHONPATH': ''}, capture_output=True, text=True,
    )
    assert missing_xc.returncode == 2
    assert '--xc' in missing_xc.stderr

    # Launch through a staged copy of python_entrypoint.py to catch sys.path shadowing
    # between scripts/pyscf/cli.py and scripts/cf22d/cli.py and verify arbitrary --xc passes validation.
    entrypoint_src = Path(__file__).resolve().parents[2] / 'backend/src/research_agent/jobs/python_entrypoint.py'
    staged_ep = installed / '.coragent' / 'python_entrypoint.py'
    staged_ep.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(entrypoint_src, staged_ep)
    staged_run = subprocess.run(
        [
            sys.executable, str(staged_ep), '["_shared"]',
            'scripts/pyscf/run.py', '--xyz', str(xyz), '--task', 'sp', '--xc', 'b3lyp',
            '--output-dir', str(tmp_path / 'staged-out'),
        ],
        cwd=installed, env={**os.environ, 'PYTHONPATH': ''}, capture_output=True, text=True,
    )
    assert 'entrypoint-error/1' not in staged_run.stderr, staged_run.stderr
    assert 'TypeError' not in staged_run.stderr, staged_run.stderr
    assert 'only permits xc=CF22D' not in staged_run.stderr, staged_run.stderr

    # Verify general functional + density_fit + disp flow cleanly through shared CLI and runner config.
    for extra in (SKILLS / '_shared', SKILLS / 'scripts/cf22d'):
        if str(extra) not in sys.path:
            sys.path.insert(0, str(extra))
    spec_cli = importlib.util.spec_from_file_location('test_pyscf_cli', SKILLS / 'scripts/pyscf/cli.py')
    pyscf_cli = importlib.util.module_from_spec(spec_cli)
    spec_cli.loader.exec_module(pyscf_cli)
    parsed = pyscf_cli.parse_arguments([
        '--xyz', str(xyz), '--task', 'ts_verify', '--xc', 'b3lyp', '--basis', 'def2-tzvp',
        '--density-fit', '--disp', 'd3bj', '--output-dir', str(tmp_path / 'res'),
    ])
    assert parsed.xc == 'b3lyp'
    assert parsed.density_fit is True
    assert parsed.disp == 'd3bj'

    spec_runner = importlib.util.spec_from_file_location('test_pyscf_runner', SKILLS / 'scripts/cf22d/runner.py')
    pyscf_runner = importlib.util.module_from_spec(spec_runner)
    sys.modules['test_pyscf_runner'] = pyscf_runner
    spec_runner.loader.exec_module(pyscf_runner)
    parsed.task = 'ts_freq'
    cfg = pyscf_runner.build_config(parsed, allow_any_xc=True)
    assert cfg.xc == 'b3lyp'
    assert cfg.density_fit is True
    assert cfg.disp == 'd3bj'

    df_called = []
    class FakeMF:
        def __init__(self, mol, xc):
            self.mol, self.xc, self.disp = mol, xc, None
            self.grids = SimpleNamespace(level=0)
            self.conv_tol = 0.0
            self.max_cycle = 0
        def density_fit(self):
            df_called.append(True)
            return self
    fake_dft = SimpleNamespace(KS=lambda mol, xc: FakeMF(mol, xc))
    mf = pyscf_runner._build_method(fake_dft, 'mol', cfg)
    assert mf.xc == 'b3lyp'
    assert mf.disp == 'd3bj'
    assert df_called == [True]


def test_report_bash_preserves_source_digests_and_accepts_empty_output(tmp_path):
    source = tmp_path/'result.json'
    source.write_text(json.dumps({'method':'fixture','validated':True,'steps':[{'task':'sp','energy_hartree':-1}]}))
    out = tmp_path/'results'; out.mkdir()
    run = subprocess.run(['bash', '-c', 'exec "$@"', 'report', sys.executable,
                          str(SKILLS/'scripts/chemical-report/build.py'), '--result', f'local={source}',
                          '--output-dir', str(out)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    report = json.loads((out/'report.json').read_text())
    assert report['results'][0]['energy_hartree'] == -1
    assert report['sources'][0]['path'] == str(source)
    assert report['schema_version'] == 'science-report/3'
    assert report['results'][0]['checks_passed'] is None
    assert report['sources'][0]['sha256'] == 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest()
    assert (out/'report.md').is_file()


def test_report_refuses_to_overwrite_existing_output(tmp_path):
    source = tmp_path/'input.json'; source.write_text('{"validated":false}')
    out = tmp_path/'out'; out.mkdir()
    previous = out/'report.md'; previous.write_text('keep me')
    run = subprocess.run([sys.executable, str(SKILLS/'scripts/chemical-report/build.py'), '--result', f'local={source}',
                          '--output-dir', str(out)], capture_output=True, text=True)
    assert run.returncode != 0
    assert 'refusing to overwrite' in run.stderr
    assert previous.read_text() == 'keep me'
    assert not (out/'report.json').exists()


def test_report_reads_environment_from_job_identity_instead_of_method_label(tmp_path):
    job = tmp_path/'runs/jobs/job_test'; (job/'results').mkdir(parents=True)
    (tmp_path/'operations/jobs').mkdir(parents=True)
    (tmp_path/'operations/jobs/job_test.json').write_text(json.dumps({'job_id': 'job_test', 'platform': 'local'}))
    (job/'receipt.json').write_text(json.dumps({'job_id': 'job_test', 'cwd': str(job)}))
    (job/'results/result.json').write_text(json.dumps({'method': 'GFN2-xTB', 'validated': True, 'steps': [{'task': 'sp', 'energy_hartree': -5}]}))
    out = tmp_path/'report'
    run = subprocess.run([sys.executable, str(SKILLS/'scripts/chemical-report/build.py'), '--job', str(job), '--output-dir', str(out)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    result = json.loads((out/'report.json').read_text())['results'][0]
    assert result['environment'] == 'local' and result['method'] == 'GFN2-xTB'
    assert result['checks_passed'] is None
    assert result['scientific_validation'] == 'not_assessed'


@pytest.mark.parametrize('skill', ['cf22d', 'xtb', 'gaussian'])
@pytest.mark.parametrize('atom,multiplicity', [('H 0 0 0', '1'), ('H NaN 0 0', '2'), ('Qq 0 0 0', '2')])
def test_runners_reject_bad_geometry_or_electronic_state_before_execution(tmp_path, skill, atom, multiplicity):
    if skill == 'gaussian' and importlib.util.find_spec('numpy') is None:
        pytest.skip('fixture environment lacks NumPy for Gaussian parser')
    source = tmp_path/'input.xyz'; source.write_text('1\ninvalid input\n'+atom+'\n')
    marker = tmp_path/'executed'
    executable = tmp_path/'solver'
    executable.write_text(f'#!/bin/sh\ntouch "{marker}"\n'); executable.chmod(0o755)
    command = [sys.executable, str(SKILLS/'scripts'/skill/'run.py'), '--xyz', str(source),
               '--task', 'sp', '--multiplicity', multiplicity, '--output-dir', str(tmp_path/'out')]
    if skill != 'cf22d': command += ['--executable', str(executable)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    assert not marker.exists() and not (tmp_path/'out').exists()
    assert any(message in result.stderr for message in ('electron count', 'non-finite', 'element symbol'))


@pytest.mark.parametrize('skill', ['xtb', 'gaussian'])
def test_doublet_runner_and_report_separate_numeric_checks_from_scientific_acceptance(tmp_path, skill):
    if skill == 'gaussian' and importlib.util.find_spec('numpy') is None:
        pytest.skip('fixture environment lacks NumPy for Gaussian parser')
    source = tmp_path/'hydrogen.xyz'; source.write_text('1\nH atom\nH 0D0 0 0\n')
    program = tmp_path/'solver'
    if skill == 'xtb':
        body = 'printf "%s\\n" "$@" > args.txt\n'
        output = 'Hamiltonian GFN2-xTB\nconvergence criteria satisfied after 3 iterations\n| TOTAL ENERGY -0.4 Eh\n* finished run on today\n'
    else:
        body = 'cat > supplied.gjf\n'
        output = ' #p M062X/6-31G** SP SCF=Tight Int=UltraFine\n ----------------\n SCF Done: E(UM062X) = -0.4 A.U.\n Normal termination of Gaussian\n'
    program.write_text('#!/bin/sh\n'+body+"cat <<'RESULT'\n"+output+'RESULT\n'); program.chmod(0o755)
    out = tmp_path/'out'
    run = subprocess.run([sys.executable, str(SKILLS/'scripts'/skill/'run.py'), '--xyz', str(source),
                          '--task', 'sp', '--multiplicity', '2', '--executable', str(program),
                          '--output-dir', str(out)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    if skill == 'xtb':
        args = (out/'sp/args.txt').read_text().splitlines()
        assert args[args.index('--uhf')+1] == '1'
    else:
        assert '\n0 2\n' in (out/'sp/supplied.gjf').read_text()
    record = json.loads((out/'result.json').read_text())
    assert record['schema_version'] == 'science-result/3' and record['multiplicity'] == 2
    expected = 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest()
    assert record['input_sha256'] == record['steps'][0]['input_sha256'] == expected
    assert record['steps'][0]['geometry_sha256'] == expected
    assert record['scripts'] and all(value == 'sha256:' + hashlib.sha256((SKILLS/name).read_bytes()).hexdigest()
                                     for name, value in record['scripts'].items())
    assert record['checks_passed'] is True and record['scientific_validation'] == 'not_assessed'
    assert 'validated' not in record and 'spin' not in record
    report = tmp_path/'report'
    made = subprocess.run([sys.executable, str(SKILLS/'scripts/chemical-report/build.py'), '--result',
                           'local='+str(out/'result.json'), '--output-dir', str(report)], capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    rows = json.loads((report/'report.json').read_text())['results']
    assert len(rows) == 1 and rows[0]['checks_passed'] is True
    assert rows[0]['scientific_validation'] == 'not_assessed'
    assert rows[0]['input_sha256'] == expected


def test_shared_xyz_reader_requires_explicit_frame_and_preserves_trajectory_identity(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location('science_xyz', SKILLS/'_shared/xyz.py')
    xyz = importlib.util.module_from_spec(spec); spec.loader.exec_module(xyz)
    path = tmp_path/'trajectory.xyz'
    path.write_text('1\nenergy: -1.0\nH 0 0 0\n1\nenergy: -0.9\nH 1D0 0 0\n')
    with pytest.raises(ValueError, match='exactly one'):
        xyz.read_xyz(path)
    assert xyz.read_xyz(path, 'last') == [('H', 1.0, 0.0, 0.0)]
    assert xyz.xyz_frame_metadata(path)['frames'][1]['energy_hartree'] == -0.9
    path.write_text(path.read_text().replace('H 1D0', 'He 1D0'))
    with pytest.raises(ValueError, match='element order'):
        xyz.read_xyz_frames(path)


def test_report_normalizes_only_legacy_runner_digests(tmp_path):
    import runpy
    build = runpy.run_path(str(SKILLS/'scripts/chemical-report/build.py'))['build']
    source = tmp_path/'result.json'
    legacy = {'schema_version': 'science-result/2', 'method': 'fixture', 'checks_passed': True,
              'input_sha256': 'a'*64, 'steps': [{'task': 'sp', 'input_sha256': 'b'*64}]}
    source.write_text(json.dumps(legacy))
    row = build([f'local={source}'])['results'][0]
    assert row['checks_passed'] is True and row['input_sha256'] == 'sha256:' + 'b'*64
    assert json.loads(source.read_text()) == legacy
    current = {**legacy, 'schema_version': 'science-result/3', 'input_sha256': 'a'*64, 'steps': [{'task': 'sp', 'input_sha256': 'sha256:' + 'b'*64}]}
    source.write_text(json.dumps(current))
    with pytest.raises(ValueError, match='sha256:'):
        build([f'local={source}'])
    current['input_sha256'] = 'sha256:' + 'a'*64
    current['scripts'] = None
    source.write_text(json.dumps(current))
    build([f'local={source}'])
    current['scripts'] = ['sha256:' + 'a'*64]
    source.write_text(json.dumps(current))
    with pytest.raises(ValueError, match='scripts must be an object'):
        build([f'local={source}'])


def test_render_digest_matches_input_file(tmp_path, monkeypatch):
    import importlib.metadata
    import runpy
    from types import SimpleNamespace
    directory = SKILLS/'scripts/chemical-report'
    source, out = tmp_path/'input.xyz', tmp_path/'out'
    source.write_text('1\nH atom\nH 0 0 0\n')
    monkeypatch.syspath_prepend(str(directory))
    monkeypatch.setitem(sys.modules, 'xyzrender.cli', SimpleNamespace(main=lambda: Path(sys.argv[-1]).touch()))
    monkeypatch.setattr(importlib.metadata, 'version', lambda name: 'fixture')
    monkeypatch.setattr(sys, 'argv', ['render.py', '--xyz', str(source), '--output-dir', str(out)])
    runpy.run_path(str(directory/'render.py'))['main']()
    result = json.loads((out/'render.json').read_text())
    assert result['schema_version'] == 'molecular-render/2'
    assert result['input_sha256'] == 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest()
