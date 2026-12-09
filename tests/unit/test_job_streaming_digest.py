"""Large scientific files must not require equally large controller memory."""
import os
import subprocess
import sys


def test_job_hashes_with_less_free_address_space_than_the_file(tmp_path):
    program = r'''
import hashlib, json, resource, sys
from pathlib import Path
from types import SimpleNamespace
from research_agent.foundation.io import file_sha256
from research_agent.jobs.inputs import content_digest
from research_agent.jobs.outputs import collect_outputs
from research_agent.jobs.staged import StagedJobPlatform
root = Path(sys.argv[1])
path = root / 'checkpoint'
with path.open('wb') as stream: stream.truncate(64 * 1024 * 1024)
# Reserve only 16 MiB above the interpreter's current virtual size.
size = int(Path('/proc/self/statm').read_text().split()[0]) * resource.getpagesize()
resource.setrlimit(resource.RLIMIT_AS, (size + 16 * 1024 * 1024,) * 2)
digest = hashlib.sha256()
for _ in range(64): digest.update(bytes(1024 * 1024))
expected = digest.hexdigest()
assert file_sha256(path) == content_digest(path) == expected
rows, validation = collect_outputs(root, [{'path': path.name, 'required': True}])
assert validation['complete'] and rows[0]['sha256'] == expected
assert content_digest(root) == hashlib.sha256(json.dumps({'checkpoint': expected}, sort_keys=True).encode()).hexdigest()
spec = SimpleNamespace(cwd=root, inputs=[path], stdin=None)
assert expected in StagedJobPlatform._input_guard(spec)
'''
    subprocess.run([sys.executable, '-B', '-c', program, str(tmp_path)], env=dict(os.environ), check=True, timeout=30)


def test_streaming_digest_handles_symlinked_ancestors_and_rejects_symlinks_and_fifos(tmp_path):
    import hashlib
    from types import SimpleNamespace
    import pytest
    from research_agent.foundation.io import file_sha256
    from research_agent.jobs.outputs import collect_outputs
    from research_agent.jobs.staged import StagedJobPlatform

    real_root = tmp_path / 'real_mount'
    real_root.mkdir()
    payload = real_root / 'result.bin'
    payload.write_bytes(b'verified-payload')
    expected = hashlib.sha256(b'verified-payload').hexdigest()

    # Symlinked ancestor mount (e.g. /scratch -> /mnt/scratch) must work for outputs & staged inputs.
    mount_link = tmp_path / 'scratch_link'
    mount_link.symlink_to(real_root)
    rows, validation = collect_outputs(mount_link, [{'path': 'result.bin', 'required': True}])
    assert validation['complete'] and rows[0]['sha256'] == expected and rows[0]['size'] == len(b'verified-payload')
    spec = SimpleNamespace(cwd=mount_link, inputs=[mount_link / 'result.bin'], stdin=None)
    assert expected in StagedJobPlatform._input_guard(spec)

    # Direct symlinks and FIFOs must fail fast without blocking.
    link_file = real_root / 'alias.bin'
    link_file.symlink_to(payload)
    with pytest.raises(OSError):
        file_sha256(link_file)
    fifo = real_root / 'pipe.fifo'
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        file_sha256(fifo)


def test_file_sha256_retries_transient_eagain_during_nfs_delegation_recall(tmp_path, monkeypatch):
    import errno
    import hashlib
    from research_agent.foundation import io as io_mod

    payload = tmp_path / 'remote_written.json'
    payload.write_bytes(b'{"ok":true}')
    expected = hashlib.sha256(b'{"ok":true}').hexdigest()
    real_open = io_mod._open_regular
    attempts = 0

    def flaky_open(path, flags, mode=0o600):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise BlockingIOError(errno.EAGAIN, 'Resource temporarily unavailable', str(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(io_mod, '_open_regular', flaky_open)
    assert io_mod.file_sha256(payload) == expected
    assert attempts == 3
