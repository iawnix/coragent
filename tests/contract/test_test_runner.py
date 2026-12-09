"""Runner regressions: ownership, timeout cleanup and fail-closed networking."""
import json
import os
from pathlib import Path
import subprocess
import sys

from tools.test.runner import changes, child_environment
from tools.test.supervisor import Supervisor, alive, identity
from tests.support.repo import REPO_ROOT
import pytest


def run_layout(tmp_path):
    for name in ('logs','report','sockets'): (tmp_path/name).mkdir()
    return tmp_path


def test_child_environment_pins_tri_state_inside_private_run(tmp_path):
    run = tmp_path / "runs" / "test"
    run.mkdir(parents=True)
    dependencies = {
        "python": tmp_path / "python",
        "node": tmp_path / "node",
        "pi": tmp_path / "pi",
    }

    env = child_environment(tmp_path, run, dependencies)

    assert Path(env["TRI_DATA_DIR"]) == run / "data" / "tri"
    assert Path(env["TRI_DB"]) == run / "data" / "tri" / "tri.db"
    assert Path(env["TRI_DB"]).is_relative_to(tmp_path)


@pytest.mark.parametrize('previous', [0, 1])
def test_supervisor_restores_callers_child_subreaper_state(tmp_path, previous):
    # An isolated caller makes both initial states deterministic, regardless of
    # which process-management tests ran earlier in this pytest shard.
    program = '''
import ctypes
import sys
from pathlib import Path
from tools.test.supervisor import Supervisor

libc = ctypes.CDLL(None, use_errno=True)
previous = int(sys.argv[2])
assert libc.prctl(36, previous, 0, 0, 0) == 0
run = Path(sys.argv[1])
for name in ('logs', 'report', 'sockets'):
    (run / name).mkdir()
supervisor = Supervisor(run)
try:
    current = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(current), 0, 0, 0) == 0
    assert current.value == 1
finally:
    supervisor.close()
assert libc.prctl(37, ctypes.byref(current), 0, 0, 0) == 0
assert current.value == previous, 'Supervisor leaked child-subreaper state into its caller'
'''
    subprocess.run([sys.executable, '-c', program, str(tmp_path), str(previous)],
                   env=dict(os.environ, PYTHONPATH=str(REPO_ROOT)), check=True)


def test_process_exiting_during_proc_read_is_absent(monkeypatch):
    def vanished(path, *args, **kwargs):
        raise ProcessLookupError('process exited during procfs read')
    monkeypatch.setattr(Path, 'read_text', vanished)
    assert identity(12345) is None
    assert not alive({'pid': 12345, 'start': '1'})


def test_timeout_stops_detached_descendants_and_preserves_first_log(tmp_path):
    run=run_layout(tmp_path)
    supervisor=Supervisor(run)
    program=('import subprocess,sys,time;'
             'subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session=True);'
             'print("synthetic-first-failure",flush=True);time.sleep(60)')
    try:
        result=supervisor.execute([sys.executable,'-c',program],cwd=tmp_path,env=dict(os.environ),name='timeout',timeout=1)
        assert result['status']=='timeout'
    finally:
        cleanup=supervisor.close()
    assert cleanup['status']=='passed'
    ledger=json.loads((run/'services.json').read_text())
    assert len(ledger['processes'])>=2
    assert not any(alive(item) for item in ledger['processes'])
    assert 'synthetic-first-failure' in (run/'logs/timeout.log').read_text()


def test_reused_pid_identity_cannot_be_signalled():
    owner=identity(os.getpid())
    assert alive(owner)
    assert not alive({**owner,'start':'different-start-time'})


def test_network_namespace_permits_loopback_but_has_no_external_route(tmp_path):
    program=('import socket;'
             's=socket.socket();s.bind(("127.0.0.1",0));s.listen();'
             'c=socket.create_connection(s.getsockname(),timeout=1);a,_=s.accept();'
             'c.close();a.close();s.close();'
             'x=socket.socket();x.settimeout(1);'
             'code=x.connect_ex(("192.0.2.1",443));assert code!=0')
    result=subprocess.run(['unshare','--user','--map-root-user','--net','--mount',sys.executable,
                           str(REPO_ROOT/'tools/test/offline.py'),sys.executable,'-c',program],
                          stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    assert result.returncode==0


def test_killed_supervisor_cannot_leave_a_detached_namespace_child(tmp_path):
    import signal
    import time
    from tools.test.supervisor import descendants
    run=run_layout(tmp_path)
    ready=tmp_path/'ready'
    payload=('import subprocess,sys,time;from pathlib import Path;'
             'subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session=True);'
             f'Path({str(ready)!r}).write_text("ready");time.sleep(60)')
    command=['unshare','--user','--map-root-user','--net','--pid','--fork','--kill-child=KILL','--mount-proc',
             sys.executable,str(REPO_ROOT/'tools/test/offline.py'),sys.executable,'-c',payload]
    program=('from pathlib import Path;import os;from tools.test.supervisor import Supervisor;'
             f's=Supervisor(Path({str(run)!r}));'
             f's.execute({command!r},cwd=Path({str(run)!r}),env=dict(os.environ),name="killed",timeout=60)')
    env=dict(os.environ,PYTHONPATH=str(REPO_ROOT))
    owner=subprocess.Popen([sys.executable,'-c',program],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    captured=[]
    try:
        deadline=time.monotonic()+5
        while not ready.exists() and time.monotonic()<deadline:
            assert owner.poll() is None
            time.sleep(0.02)
        assert ready.exists()
        captured=descendants(owner.pid)
        assert len(captured)>=3
        owner.kill();owner.wait()
        deadline=time.monotonic()+5
        while any(alive(item) for item in captured) and time.monotonic()<deadline: time.sleep(0.02)
        assert not any(alive(item) for item in captured)
    finally:
        if owner.poll() is None: owner.kill();owner.wait()
        for item in captured:
            if alive(item): os.kill(item['pid'],signal.SIGKILL)


def test_shared_dependency_mounts_are_read_only():
    import errno
    if 'CORAGENT_TEST_DEPENDENCIES' not in os.environ:
        pytest.skip('shared dependency mounts are only available in the isolated test runner')
    paths=json.loads(os.environ['CORAGENT_TEST_DEPENDENCIES'])
    assert paths
    for directory in paths:
        destination=Path(directory)/f'.mutation-probe-{os.getpid()}'
        try:
            destination.write_text('synthetic')
        except OSError as error:
            assert error.errno==errno.EROFS
        else:
            destination.unlink()
            raise AssertionError('Shared dependency environment was writable')


def test_replay_restores_file_selection_workers_seed_and_extra_arguments():
    from argparse import Namespace
    from tools.test.runner import execution_config
    original = Namespace(seed=42, workers=3, files=['tests/unit/test_cf22d_thermochemistry.py'], extra=['-q'], timeout=60)
    saved = {'seed': original.seed, 'execution': execution_config(original)}
    replay = Namespace(seed=None, workers=None, files=[], extra=[], timeout=None)
    assert execution_config(replay, saved) == saved['execution']
    assert vars(replay) == vars(original)
    replay.workers = 4
    with pytest.raises(ValueError, match='overrides'):
        execution_config(replay, saved)


@pytest.mark.parametrize('seed,workers,timeout', [(-1, 1, None), (2**32, 1, None), (42, 0, None), (42, 1, 0), (42, 1, -5)])
def test_execution_config_rejects_invalid_seed_and_workers(seed, workers, timeout):
    from argparse import Namespace
    from tools.test.runner import execution_config
    with pytest.raises(ValueError):
        execution_config(Namespace(seed=seed, workers=workers, files=[], extra=[], timeout=timeout))


def test_test_environment_lock_requires_sha256_and_binds_input_bytes(tmp_path):
    import hashlib
    from tools.test.environment import validate_test_lock, verify_receipt
    lock = tmp_path / 'lock.txt'
    url = 'https://conda.anaconda.org/conda-forge/linux-64/python-fixture.conda'
    for suffix in ('', '#' + 'a' * 32, '#' + 'g' * 64):
        lock.write_text('@EXPLICIT\n' + url + suffix + '\n')
        with pytest.raises(ValueError, match='SHA-256'):
            validate_test_lock(lock)
    lock.write_text('@EXPLICIT\n' + url + '#' + 'a' * 64 + '\n')
    assert validate_test_lock(lock) == hashlib.sha256(lock.read_bytes()).hexdigest()
    assert validate_test_lock(REPO_ROOT / 'tools/test/environment.lock.txt')
    assert validate_test_lock(REPO_ROOT / 'environment.lock.txt')
    # Tampered receipt lock digest is rejected for both python and host components.
    fake_dep = tmp_path / 'depkey'
    fake_dep.mkdir()
    (fake_dep / '.prepared.json').write_text(json.dumps({'component': 'host', 'key': 'depkey', 'lock_sha256': '0' * 64}))
    with pytest.raises(RuntimeError, match='lock digest mismatch'):
        verify_receipt(REPO_ROOT, 'host', fake_dep)
