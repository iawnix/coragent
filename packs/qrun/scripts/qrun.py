#!/usr/bin/env python3
"""Qrun: a host-local durable FIFO queue for modern and older Linux hosts.

This stdlib-only file can be installed on an execution host without CoRAgent.
The same JSON handler is called directly or over SSH. Only the single queue
daemon writes the SQLite ledger; calculation processes never access it.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import resource
import signal
import shutil
import shlex
import socket
import socketserver
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

PROTOCOL = "coragent-external-job/1"
VIEW_VERSION = 'qrun-view/1'
CLI_VERSION = 'qrun-cli/1'
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out"}
ACTIVE = {"starting", "running", "stopping", "unknown"}
MAX_MESSAGE = 1024 * 1024
DAEMON_CHILDREN = {}
READ_ACTIONS = {'overview', 'resources', 'jobs', 'show', 'logs'}
PENDING_SQL = "state NOT IN ('succeeded','failed','cancelled','timed_out') OR cleaned=0"
SNAPSHOT_ACTIONS = READ_ACTIONS | {'probe', 'status', 'status_many'}


def now():
    return datetime.now(timezone.utc).isoformat()


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def clean_environment():
    uid = os.getuid()
    runtime_dir = (os.environ.get('XDG_RUNTIME_DIR') or '').strip() or f"/run/user/{uid}"
    return {"HOME": pwd.getpwuid(uid).pw_dir, "PATH": os.defpath, "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus"}


def parse_memory_mb(value):
    """Parse integer MiB or human sizes like 512M, 4G, 1T into positive MiB."""
    if isinstance(value, int):
        if value < 1:
            raise ValueError('memory must be positive')
        return value
    text = str(value).strip().upper()
    match = re.fullmatch(r'(\d+)\s*(K|KB|KIB|M|MB|MIB|G|GB|GIB|T|TB|TIB)?', text)
    if not match:
        raise ValueError('invalid memory size (expected e.g. 512M, 4G, or MiB integer): ' + str(value))
    amount = int(match.group(1))
    unit = match.group(2) or 'M'
    if unit.startswith('K'):
        result = max(1, (amount + 1023) // 1024) if amount > 0 else 0
    elif unit.startswith('M'):
        result = amount
    elif unit.startswith('G'):
        result = amount * 1024
    else:
        result = amount * 1024 * 1024
    if result < 1:
        raise ValueError('memory must be positive')
    return result


def detect_gpus(configured_ids=None):
    """Read-only stdlib GPU device probe for NVIDIA and AMD/ROCm hosts."""
    dev = Path('/dev')
    nvidia = sorted(p.name for p in dev.glob('nvidia[0-9]*') if p.name[6:].isdecimal()) if dev.is_dir() else []
    amd = sorted(p.name for p in (dev / 'dri').glob('renderD*')) if (dev / 'dri').is_dir() else []
    smi_rows = []
    warnings = []
    if shutil.which('nvidia-smi'):
        try:
            res = subprocess.run(['nvidia-smi', '--query-gpu=index,uuid,name', '--format=csv,noheader'],
                                 capture_output=True, text=True, timeout=3)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = [p.strip() for p in line.split(',', 2)]
                    if len(parts) >= 2:
                        smi_rows.append({'index': parts[0], 'uuid': parts[1], 'name': parts[2] if len(parts) > 2 else ''})
            else:
                detail = (res.stderr or res.stdout or '').strip()
                warnings.append(f'nvidia-smi exited with status {res.returncode}' + (f': {detail}' if detail else ''))
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f'nvidia-smi probe failed: {exc}')
    vendor = 'nvidia' if (nvidia or smi_rows) else 'amd' if amd else 'none'
    detected_indices = [row['index'] for row in smi_rows] or [name[6:] for name in nvidia] or [str(i) for i in range(len(amd))]
    detected_uuids = {row['uuid'] for row in smi_rows if row.get('uuid')}
    valid = True
    if configured_ids:
        known = set(detected_indices) | detected_uuids
        if not known:
            valid = False
            warnings.append('no GPU devices detected on host for configured gpu_ids')
        else:
            missing = [gid for gid in configured_ids if gid not in known]
            if missing:
                valid = False
                warnings.append('configured GPU identifier(s) not detected: ' + ', '.join(missing))
    return {'vendor': vendor, 'detected_count': len(detected_indices), 'nvidia_devices': nvidia,
            'amd_render_devices': amd, 'gpu_ids_valid': valid, 'warnings': warnings}


def walltime_to_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?!0+:00:00$)[0-9]+:[0-5][0-9]:[0-5][0-9]', value):
        raise RequestError('walltime must be positive HH:MM:SS', outcome='not_submitted')
    hours, minutes, seconds = map(int, value.split(':'))
    return hours * 3600 + minutes * 60 + seconds


def effective_timeout(request):
    timeout = request.get('timeout_seconds')
    walltime = (request.get('resources') or {}).get('walltime')
    if walltime is None:
        return timeout
    seconds = walltime_to_seconds(walltime)
    return min(timeout, seconds) if timeout is not None else seconds


def read_cgroup_oom_kills(group):
    if not group:
        return None
    try:
        fields = dict(line.split()[:2] for line in (group / 'memory.events').read_text().splitlines() if line.strip())
        if 'oom_kill' not in fields:
            return None
        return int(fields['oom_kill'])
    except (OSError, ValueError):
        return None


def replace_durably(temporary, path):
    os.replace(temporary, path)
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def atomic_json(path, value):
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    temporary = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        replace_durably(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def lock(path, *, nonblocking=False):
    with Path(path).open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield


def private_root(path):
    path = Path(path).expanduser()
    if not path.is_absolute() or '..' in path.parts or path == Path('/'):
        raise ValueError('state directory must be an absolute dedicated path')
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('state directory must not contain symlinks')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = path.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('state directory must be owned by this user with mode 0700')
    return path


class RequestError(ValueError):
    def __init__(self, message, *, outcome='unknown', code='qrun_error'):
        super().__init__(message)
        self.outcome = outcome
        self.code = code


class QueryError(RuntimeError):
    """Keep a daemon/transport error intact for the operator CLI."""
    def __init__(self, error):
        super().__init__(error['message'])
        self.error = error


class Systemd:
    """One implementation for all Qrun hosts; no SSH logic belongs here."""

    def __init__(self, root, *, pin_cpus=False):
        self.root = root
        self.pin_cpus = bool(pin_cpus)

    def command(self, argv):
        return subprocess.run(argv, env=clean_environment(), capture_output=True,
                              text=True, timeout=15)

    def probe(self):
        controllers = Path('/sys/fs/cgroup/cgroup.controllers')
        required = {'cpu', 'memory', 'cpuset'} if self.pin_cpus else {'cpu', 'memory'}
        if not controllers.is_file() or not required <= set(controllers.read_text().split()):
            if self.pin_cpus:
                raise RuntimeError('Qrun with pin_cpus requires cgroup v2 cpu, memory, and cpuset controllers')
            raise RuntimeError('Qrun requires cgroup v2 CPU and memory controllers')
        try:
            result = self.command(['systemctl', '--user', 'show-environment'])
        except FileNotFoundError:
            raise RuntimeError('user systemd manager unavailable') from None
        if result.returncode:
            raise RuntimeError('user systemd manager unavailable')

    def unit_snapshot(self, units):
        # Bound argv and isolate a failed systemctl invocation to its own chunk.
        snapshot = {}
        for offset in range(0, len(units), 128):
            batch = units[offset:offset + 128]
            try:
                result = self.command(['systemctl', '--user', 'show', *batch,
                    '--property=Id,LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,Description,ControlGroup'])
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                # TimeoutExpired includes the entire batch argv. Keep each
                # job's persisted error bounded and free of other unit IDs.
                error = f'cannot observe systemd unit ({type(exc).__name__})'
                snapshot.update(dict.fromkeys(batch, error))
                continue
            # Match explicit identities, never output order. Missing or ambiguous
            # records must keep their allocation until a later observation.
            records = {}
            for block in result.stdout.split('\n\n'):
                values = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
                unit = values.get('Id')
                if unit in batch:
                    # Preserve explicit not-found observations even on versions
                    # of systemctl that exit nonzero for missing units.
                    valid = not result.returncode or values.get('LoadState') == 'not-found'
                    records[unit] = values if valid and unit not in records else None
            snapshot.update(records)
        return snapshot

    def inspect(self, job, *, snapshot=None):
        if snapshot is None:
            snapshot = self.unit_snapshot([job['unit']])
        values = snapshot.get(job['unit'])
        if isinstance(values, str):
            raise RuntimeError(values)
        if not values:
            raise RuntimeError('cannot observe systemd unit')
        if values.get('LoadState') == 'not-found':
            path = self.root / 'jobs' / job['id'] / 'unit.json'
            if path.exists():
                saved = json.loads(path.read_text())
                if saved.get('unit') != job['unit'] or saved.get('boot') != boot_id():
                    raise RuntimeError('stored systemd identity mismatch')
                if self.group_empty(saved['group']):
                    return {'state': 'finished', 'result': 'unit-removed', 'exit_code': None}
            return {'state': 'missing'}
        if values.get('LoadState') != 'loaded':
            raise RuntimeError('cannot observe systemd unit')
        if values.get('Description') != 'Qrun ' + job['id']:
            raise RuntimeError('systemd unit identity mismatch')
        group = values.get('ControlGroup')
        if group:
            path = self.root / 'jobs' / job['id'] / 'unit.json'
            identity = {'unit': job['unit'], 'boot': boot_id(), 'group': group}
            try:
                saved = read_json(path)
            except ValueError:
                saved = None
            if saved != identity:
                atomic_json(path, identity)
        active, substate = values.get('ActiveState'), values.get('SubState')
        if active in {'activating', 'deactivating'} or substate == 'running':
            return {'state': 'running'}
        if active not in {'inactive', 'failed'} and not (active == 'active' and substate == 'exited'):
            raise RuntimeError('unrecognized systemd unit state')
        # A stopped main PID alone does not prove its descendants have exited.
        if group and not self.group_empty(group):
            return {'state': 'running'}
        raw_status = values.get('ExecMainStatus', '').strip()
        raw_code = values.get('ExecMainCode', '').strip()
        return {'state': 'finished', 'result': values.get('Result'),
                'exit_code': int(raw_status) if raw_status and raw_status.lstrip('-').isdigit() else None,
                'exit_kind': int(raw_code) if raw_code and raw_code.lstrip('-').isdigit() else None}

    @staticmethod
    def group_empty(group):
        relative = Path(group.lstrip('/'))
        if not group.startswith('/') or '..' in relative.parts or not relative.parts:
            raise RuntimeError('invalid systemd control group')
        directory = Path('/sys/fs/cgroup') / relative
        if not directory.exists():
            return True
        return 'populated 0' in (directory / 'cgroup.events').read_text().splitlines()

    def start(self, job):
        # Retain units until the durable terminal record has been committed.
        timeout = effective_timeout(json.loads(job['request']))
        limits = ['--property=RuntimeMaxSec=' + str(timeout + 5) + 's'] if timeout else []
        cpu_ids = json.loads(job['cpu_ids']) if job.get('cpu_ids') else []
        if cpu_ids:
            limits.append('--property=AllowedCPUs=' + ','.join(str(cpu) for cpu in cpu_ids))
        args = ['systemd-run', '--user', '--quiet', '--unit=' + job['unit'],
                '--property=Description=Qrun ' + job['id'], '--property=Type=exec',
                '--property=RemainAfterExit=yes', '--property=KillMode=control-group',
                '--property=TimeoutStopSec=5s', '--property=SendSIGKILL=yes',
                '--property=CPUAccounting=yes', '--property=MemoryAccounting=yes',
                '--property=CPUQuota=' + str(job['cpus'] * 100) + '%',
                '--property=MemoryMax=' + str(job['memory_mb'] * 1024 * 1024),
                '--property=UMask=0077', '--property=StandardOutput=null',
                '--property=StandardError=null', *limits, '--', '/usr/bin/env', '-i',
                *[key + '=' + value for key, value in clean_environment().items()],
                sys.executable, '-B', str(Path(__file__).resolve()), '--state-dir', str(self.root),
                '_run', job['id']]
        result = self.command(args)
        if result.returncode:
            # Even a nonzero response can follow acceptance. Reconcile by unit.
            raise RuntimeError('systemd launch not acknowledged: ' + result.stderr[:500])

    def stop(self, job):
        result = self.command(['systemctl', '--user', 'stop', job['unit']])
        if result.returncode:
            raise RuntimeError('systemd stop not acknowledged')

    def cleanup(self, job):
        observed = self.inspect(job)  # Verify ownership before stopping any unit.
        if observed['state'] == 'missing':
            return False
        if observed.get('result') == 'unit-removed':
            return True
        self.stop(job)
        result = self.command(['systemctl', '--user', 'reset-failed', job['unit']])
        after = self.inspect(job)
        if after['state'] == 'missing' or after.get('result') == 'unit-removed':
            return True
        if result.returncode:
            raise RuntimeError('systemd cleanup not acknowledged')
        return False


def process_info(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return {'pid': int(pid), 'state': fields[0], 'ppid': int(fields[1]),
                'start': fields[19], 'rss': int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
                'cpu_seconds': sum(int(fields[i]) for i in (11, 12, 13, 14)) / os.sysconf('SC_CLK_TCK')}
    except (FileNotFoundError, ProcessLookupError):
        return None


def descendants(parent):
    processes = {}
    for path in Path('/proc').iterdir():
        if path.name.isdecimal():
            try:
                if path.stat().st_uid == os.getuid():
                    row = process_info(int(path.name))
                    if row:
                        processes[row['pid']] = row
            except (FileNotFoundError, ProcessLookupError):
                pass
    selected = {parent}
    while True:
        added = {pid for pid, row in processes.items() if row['ppid'] in selected} - selected
        if not added:
            return [row for pid, row in processes.items() if pid in selected and pid != parent]
        selected.update(added)


def subreaper():
    library = ctypes.CDLL(None, use_errno=True)
    if library.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER, Linux >= 3.4
        raise OSError(ctypes.get_errno(), 'Qrun requires Linux child subreapers')


def spawn_script(directory, request):
    streams = []
    env = clean_environment()
    if '_assigned_gpu_ids' in request:
        visible = ','.join(str(item) for item in request['_assigned_gpu_ids'])
        env['CUDA_VISIBLE_DEVICES'] = visible
        env['ROCR_VISIBLE_DEVICES'] = visible
    try:
        for name in ('stdout', 'stderr'):
            descriptor = os.open(directory / (name + '.log'), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            streams.append(os.fdopen(descriptor, 'ab'))
        return subprocess.Popen(['/bin/sh', request['script']], cwd=request['cwd'], env=env,
            stdin=subprocess.DEVNULL, stdout=streams[0], stderr=streams[1], start_new_session=True)
    finally:
        for stream in streams:
            stream.close()


class JobSampler:
    """Bounded rate samples survive worker/daemon exit; never used as reservations."""
    def __init__(self, directory, mode):
        self.directory, self.mode = directory, mode
        self.previous_time = time.monotonic()
        self.previous_cpu = self.peak = 0
        self.group = None
        if mode == 'systemd':
            for line in Path('/proc/self/cgroup').read_text().splitlines():
                if line.startswith('0::/'):
                    self.group = Path('/sys/fs/cgroup') / line[4:]

    def sample(self, rows=None, *, force=False, final=False):
        current = time.monotonic()
        elapsed = current - self.previous_time
        if not force and elapsed < .5:
            return
        try:
            if self.mode == 'systemd' and self.group:
                fields = dict(line.split() for line in (self.group / 'cpu.stat').read_text().splitlines())
                cpu = int(fields['usage_usec']) / 1_000_000
                memory = int((self.group / 'memory.current').read_text())
                count = len((self.group / 'cgroup.procs').read_text().split())
                source = 'cgroup-v2'
            else:
                rows = descendants(os.getpid()) if rows is None else rows
                reaped = resource.getrusage(resource.RUSAGE_CHILDREN)
                cpu = sum(row['cpu_seconds'] for row in rows) + reaped.ru_utime + reaped.ru_stime
                memory = sum(row['rss'] for row in rows)
                count, source = len(rows), 'proc-tree-sampled'
            cpu = max(cpu, self.previous_cpu)
            self.peak = max(self.peak, memory)
            atomic_json(self.directory / 'usage.json', {'sampled_at': now(), 'source': source, 'final': final,
                'cpu_seconds': round(cpu, 3), 'cpu_cores': round((cpu - self.previous_cpu) / max(elapsed, .001), 3),
                'memory_mb': round(memory / 1048576, 3), 'peak_memory_mb': round(self.peak / 1048576, 3),
                'processes': count, 'sample_interval_seconds': round(elapsed, 3)})
            self.previous_cpu, self.previous_time = cpu, current
        except (OSError, ValueError, KeyError):
            pass  # Missing samples are shown as stale, never as zero usage.


class HostSampler:
    def __init__(self):
        self.previous = None
        self.value = None
        self.when = 0

    def sample(self):
        if self.value is not None and time.monotonic() - self.when < .5:
            return self.value
        fields = [int(v) for v in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
        total, idle = sum(fields), fields[3] + fields[4]
        percent = None
        if self.previous and total > self.previous[0]:
            percent = round(100 * (1 - (idle - self.previous[1]) / (total - self.previous[0])), 1)
        memory = {line.split(':', 1)[0]: round(int(line.split()[1]) / 1024, 1)
                  for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:', 'MemAvailable:'))}
        self.value = {'sampled_at': now(), 'logical_cpus': os.cpu_count(),
            'allowed_cpus': len(os.sched_getaffinity(0)), 'cpu_busy_percent': percent,
            'memory_total_mb': memory['MemTotal'], 'memory_available_mb': memory.get('MemAvailable'),
            'load_average': list(os.getloadavg())}
        self.previous, self.when = (total, idle), time.monotonic()
        return self.value


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def read_control(root):
    path = Path(root) / 'control.json'
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {'paused': False}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'corrupt or unreadable Qrun control file ({path}): {exc}') from exc
    if not isinstance(data, dict) or type(data.get('paused')) is not bool:
        raise RuntimeError(f'invalid Qrun control file ({path}): expected object with boolean paused')
    return data


def plan_queue(config, rows, *, online=True, paused=False):
    policy = config.get('scheduling_policy', 'fifo')
    reserve_after = config.get('reserve_after_seconds', 0)
    pool_gpus = config.get('gpus', 0)
    resource_keys = ('cpus', 'memory_mb', 'gpus') if pool_gpus > 0 else ('cpus', 'memory_mb')
    active_rows = [row for row in rows if row['state'] in ACTIVE]
    reserved = {key: sum(row.get(key, 0) for row in active_rows) for key in resource_keys}
    pool_gpu_ids = list(config.get('gpu_ids') or [str(i) for i in range(pool_gpus)])
    used_gpu_ids = set()
    for row in active_rows:
        if row.get('gpu_ids'):
            used_gpu_ids.update(json.loads(row['gpu_ids']))
    pin_cpus = bool(config.get('pin_cpus', False))
    pool_cpu_ids = (sorted(os.sched_getaffinity(0))[:config['cpus']]
                    if hasattr(os, 'sched_getaffinity') else list(range(config['cpus']))) if pin_cpus else []
    used_cpu_ids = set()
    if pin_cpus:
        for row in active_rows:
            if row.get('cpu_ids'):
                used_cpu_ids.update(json.loads(row['cpu_ids']))
    remaining = {key: config.get(key, 0) - reserved[key] for key in resource_keys}
    starving_reserved = {key: 0 for key in resource_keys}
    starving_id = None
    predecessor = None
    waiting = {}
    ready_plans = []
    for row in rows:
        if row['state'] != 'queued':
            continue
        job_gpus = row.get('gpus', 0)
        free_gpu_ids = [gid for gid in pool_gpu_ids if gid not in used_gpu_ids] if pool_gpus > 0 else []
        free_cpu_ids = [cid for cid in pool_cpu_ids if cid not in used_cpu_ids] if pin_cpus else []
        exceeds = (
            any(row.get(key, 0) > config.get(key, 0) for key in resource_keys)
            or (pin_cpus and row['cpus'] > len(pool_cpu_ids))
        )
        shortfall = {
            key: max(0, row.get(key, 0) - (len(free_gpu_ids) if key == 'gpus' else remaining[key]))
            for key in resource_keys
        }
        if pin_cpus:
            shortfall['cpus'] = max(shortfall['cpus'], max(0, row['cpus'] - len(free_cpu_ids)))
        fits_raw = all(value == 0 for value in shortfall.values())
        if not online:
            reason = {'code': 'daemon_offline'}
        elif paused:
            reason = {'code': 'paused'}
        elif predecessor and policy != 'backfill':
            reason = {'code': 'fifo', 'blocked_by': predecessor}
        elif exceeds:
            reason = {'code': 'exceeds_capacity'}
        elif not fits_raw:
            reason = {'code': 'insufficient_resources', 'shortfall': shortfall}
            if (policy == 'backfill' and reserve_after > 0
                    and starving_id is None and (age(row['created_at']) or 0) >= reserve_after):
                starving_id = str(row['seq'])
                for key in starving_reserved:
                    starving_reserved[key] += row.get(key, 0)
                reason['reserving'] = True
        elif (starving_id is not None and (
            any(row.get(key, 0) > max(0, (len(free_gpu_ids) if key == 'gpus' else remaining[key]) - starving_reserved[key])
                for key in resource_keys)
            or (pin_cpus and row['cpus'] > max(0, len(free_cpu_ids) - starving_reserved['cpus']))
        )):
            reason = {'code': 'reserved_for_starving', 'blocked_by': starving_id}
        else:
            reason = {'code': 'ready'}
            assigned_gpus = free_gpu_ids[:job_gpus] if job_gpus > 0 else []
            assigned_cpus = free_cpu_ids[:row['cpus']] if pin_cpus else []
            ready_plans.append((row, assigned_gpus, assigned_cpus))
            for key in remaining:
                remaining[key] -= row.get(key, 0)
            used_gpu_ids.update(assigned_gpus)
            used_cpu_ids.update(assigned_cpus)
        waiting[row['id']] = reason
        if reason['code'] != 'ready' and predecessor is None:
            if policy == 'fifo' or (policy == 'fifo-skip-unfit' and reason['code'] != 'exceeds_capacity'):
                predecessor = str(row['seq'])
    return reserved, waiting, ready_plans


def age(timestamp, end=None):
    if not timestamp:
        return None
    return max(0, ((datetime.fromisoformat(end) if end else datetime.now(timezone.utc)) -
                   datetime.fromisoformat(timestamp)).total_seconds())


def resolve_job(rows, identifier):
    key = str(identifier)
    matches = [row for row in rows if str(row['seq']) == key]
    if len(matches) != 1:
        raise RequestError('ambiguous job ID' if matches else 'unknown job ID', code='job_not_found')
    return matches[0]


class QueueView:
    """One ledger snapshot for CLI, SSH handler and offline inspection."""
    def __init__(self, root, config, rows, *, online, host=None, gpu_probe=None, states=None):
        self.gpu_probe, self.states = gpu_probe, states
        self.root, self.config, self.rows, self.online = root, config, rows, online
        self.control = read_control(root)
        self.heartbeat = read_json(root / 'heartbeat.json', {})
        self.host = host if online and host is not None else self.heartbeat.get('host')
        self.policy = config.get('scheduling_policy', 'fifo')
        self.reserve_after_seconds = config.get('reserve_after_seconds', 0)
        self.resource_keys = ('cpus', 'memory_mb', 'gpus') if config.get('gpus', 0) > 0 else ('cpus', 'memory_mb')
        self.reserved, self.waiting, _ = plan_queue(config, rows, online=online, paused=self.control['paused'])

    def usage(self, row):
        value = read_json(self.root / 'jobs' / row['id'] / 'usage.json')
        if not value:
            return {'available': False, 'stale': True, 'sampled_at': None,
                    'cpu_cores': None, 'memory_mb': None, 'cpu_seconds': None, 'peak_memory_mb': None}
        return {**value, 'available': True, 'stale': (not self.online or
            (row['state'] in ACTIVE and (age(value['sampled_at']) > 3 or value.get('final', False)))),
            'age_seconds': round(age(value['sampled_at']), 1)}

    def job(self, row, *, detail=False):
        value = {key: row[key] for key in ('seq', 'id', 'request_id', 'state', 'cpus', 'memory_mb',
                  'created_at', 'started_at', 'finished_at', 'exit_code', 'error')}
        value.update(id=str(row['seq']), cancel_requested=bool(row['cancel']), cleaned=bool(row['cleaned']),
            execution_finished=row['state'] in TERMINAL,
            wait_reason=self.waiting.get(row['id']), usage=self.usage(row),
            wait_seconds=age(row['created_at'], row['started_at'] or row['finished_at']),
            elapsed_seconds=age(row['started_at'], row['finished_at']))
        if 'gpus' in self.resource_keys:
            value['gpus'] = row.get('gpus', 0)
        if detail:
            request = json.loads(row['request'])
            value.update(cwd=request['cwd'], script=request['script'], timeout_seconds=request.get('timeout_seconds'),
                         unit=row['unit'], gpu_ids=json.loads(row['gpu_ids']) if row.get('gpu_ids') else [],
                         cpu_ids=json.loads(row['cpu_ids']) if row.get('cpu_ids') else [])
        return value

    def overview(self):
        capacity = {key: self.config.get(key, 0) for key in self.reserved}
        usage = [self.usage(row) for row in self.rows if row['state'] in ACTIVE]
        fresh = [item for item in usage if item['available'] and not item['stale']]
        complete = self.online and len(fresh) == len(usage)
        cpu = round(sum(item['cpu_cores'] for item in fresh), 3)
        memory = round(sum(item['memory_mb'] for item in fresh), 3)
        result = {'runtime': self.config.get('runtime', 'systemd'),
            'scheduling_policy': self.policy,
            'reserve_after_seconds': self.reserve_after_seconds,
            'pin_cpus': bool(self.config.get('pin_cpus', False)),
            'memory_enforcement': 'sampled-rss' if self.config.get('runtime') == 'portable' else 'cgroup',
            'paused': self.control['paused'], 'capacity': capacity, 'reserved': self.reserved,
            'free': {key: max(0, capacity[key] - self.reserved[key]) for key in capacity},
            'overcommitted': {key: max(0, self.reserved[key] - capacity[key]) for key in capacity},
            'states': self.states if self.states is not None else dict(Counter(row['state'] for row in self.rows)), 'host': self.host,
            'job_usage': {'cpu_cores': cpu, 'memory_mb': memory, 'complete': complete,
                'total_cpu_cores': cpu if complete else None, 'total_memory_mb': memory if complete else None,
                'fresh_jobs': len(fresh), 'missing_or_stale_jobs': len(usage) - len(fresh)}}
        if self.config.get('gpus', 0) > 0:
            result['gpu_probe'] = (self.gpu_probe if self.gpu_probe is not None
                                   else detect_gpus(self.config.get('gpu_ids')))
        return result

    def query(self, request):
        result = {'view_version': VIEW_VERSION, 'online': self.online, 'stale': not self.online,
                  'source': 'daemon' if self.online else 'ledger', 'state_basis': 'ledger',
                  'observed_at': now(), 'last_heartbeat': self.heartbeat.get('sampled_at')}
        action = request['action']
        if action in {'overview', 'resources'}:
            return {**result, **self.overview()}
        if action == 'jobs':
            if 'all' in request and type(request['all']) is not bool:
                raise RequestError('all must be a boolean', code='invalid_arguments')
            states = request.get('states')
            if states is None or states == []:
                states = ACTIVE | {'queued'} if not request.get('all') else ACTIVE | TERMINAL | {'queued'}
            if (not isinstance(states, (list, set)) or any(not isinstance(state, str) for state in states)
                    or set(states) - ACTIVE - TERMINAL - {'queued'}):
                raise RequestError('invalid state filter', code='invalid_arguments')
            limit, offset = request.get('limit', 50), request.get('offset', 0)
            if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
                raise RequestError('limit must be 1..100 and offset must be nonnegative', code='invalid_arguments')
            selected = [row for row in self.rows if row['state'] in states]
            # History is newest first, while the live queue follows FIFO order.
            if request.get('all') or set(states) <= TERMINAL:
                selected.reverse()
            return {**result, 'total': len(selected), 'limit': limit, 'offset': offset,
                    'has_more': offset + limit < len(selected),
                    'next_offset': offset + limit if offset + limit < len(selected) else None,
                    'order': 'newest_first' if request.get('all') or set(states) <= TERMINAL else 'fifo',
                    'jobs': [self.job(row) for row in selected[offset:offset + limit]]}
        row = resolve_job(self.rows, request.get('identifier', ''))
        if action == 'show':
            return {**result, 'job': self.job(row, detail=True)}
        if action == 'logs':
            return {**result, **job_logs(self.root, row, request)}
        raise ValueError('unsupported query')


def job_logs(root, row, request):
    stream = request.get('stream', 'stdout')
    limit = request.get('bytes', 16384)
    offset = request.get('offset')
    if stream not in {'stdout', 'stderr'} or type(limit) is not int or not 1 <= limit <= 65536:
        raise RequestError('stream must be stdout/stderr and bytes must be 1..65536', code='invalid_arguments')
    if offset is not None and (type(offset) is not int or offset < 0):
        raise RequestError('invalid log offset', code='invalid_arguments')
    cwd = Path(json.loads(row['request'])['cwd'])
    candidates = [cwd / 'logs' / (stream + '.log'), root / 'jobs' / row['id'] / (stream + '.log')]
    for path in candidates:
        try:
            fd = open_log(path)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, 'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('log is not a regular file')
            identity = str(info.st_dev) + ':' + str(info.st_ino)
            requested_identity = request.get('identity')
            reset = offset is not None and (offset > info.st_size or (requested_identity is not None and requested_identity != identity))
            start = max(0, info.st_size - limit) if offset is None else (0 if reset else offset)
            file.seek(start)
            data = file.read(limit)
            end = file.tell()
            return {'id': str(row['seq']), 'stream': stream, 'available': True, 'text': data.decode('utf-8', errors='replace'),
                    'offset': end, 'size_bytes': info.st_size, 'identity': identity, 'reset': reset, 'truncated': start > 0,
                    'eof': end >= info.st_size, 'finished': row['state'] in TERMINAL}
    return {'id': str(row['seq']), 'stream': stream, 'available': False, 'text': '', 'offset': 0, 'size_bytes': 0,
            'identity': None, 'reset': False, 'truncated': False, 'eof': True, 'finished': row['state'] in TERMINAL}


def open_log(path):
    # Walk with directory descriptors: renames/symlinks cannot redirect a read
    # between validation and opening. Log requests never accept arbitrary paths.
    parent = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = next_fd
        return os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError('unsafe log path (symlink or inaccessible directory)') from exc
    finally:
        os.close(parent)


def query(root, request):
    """Only reads may fall back to the ledger when the daemon is unavailable."""
    try:
        answer = client(root, {'schema_version': PROTOCOL, **request}, timeout=5)
    except (ConnectionError, FileNotFoundError, TimeoutError, json.JSONDecodeError, QueryError) as exc:
        if request['action'] not in READ_ACTIONS:
            if isinstance(exc, QueryError):
                raise
            raise QueryError({'code': 'qrun_unavailable',
                'message': 'Qrun daemon unavailable or response lost; operation outcome is unknown',
                'retryable': True, 'action_outcome': 'unknown'}) from None
        config = json.loads((root / 'config.json').read_text())
        connection = sqlite3.connect((root / 'queue.sqlite3').as_uri() + '?mode=ro', uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA busy_timeout=5000')
        try:
            rows = [dict(row) for row in connection.execute('SELECT * FROM jobs ORDER BY seq')]
            answer = QueueView(root, config, rows, online=False).query(request)
        finally:
            connection.close()
    if isinstance(answer.get('error'), dict):
        raise QueryError(answer['error'])
    return answer


class Portable:
    """Unprivileged Linux runtime. Reservations and sampled RSS, not cgroup isolation."""
    def __init__(self, root):
        self.root = root
        self.children = []

    def probe(self):
        if not hasattr(os, 'sched_setaffinity') or not Path('/proc/self/task').is_dir():
            raise RuntimeError('portable Qrun requires Linux /proc and CPU affinity')
        value = ctypes.c_int()
        if ctypes.CDLL(None, use_errno=True).prctl(37, ctypes.byref(value), 0, 0, 0) != 0:
            raise RuntimeError('portable Qrun requires Linux child subreapers')

    def inspect(self, job):
        self.children = [child for child in self.children if child.poll() is None]
        directory = self.root / 'jobs' / job['id']
        result = directory / 'result.json'
        if result.exists() and json.loads(result.read_text()).get('descendants_reaped'):
            return {'state': 'finished', 'result': 'portable-exit'}
        identity = directory / 'worker.json'
        if identity.exists():
            saved = json.loads(identity.read_text())
            observed = process_info(saved['pid'])
            if (saved['boot'] == boot_id() and observed and observed['state'] != 'Z'
                    and observed['start'] == saved['start']):
                return {'state': 'running'}
        return {'state': 'missing'}

    def start(self, job, active_ids=None):
        used = set()
        if active_ids is None:
            allocation_paths = list((self.root / 'jobs').glob('*/allocation.json'))
        else:
            allocation_paths = [self.root / 'jobs' / identifier / 'allocation.json'
                                for identifier in active_ids if identifier != job['id']]
        for path in allocation_paths:
            if not path.is_file():
                continue
            row = json.loads(path.read_text())
            result = path.with_name('result.json')
            complete = result.exists() and json.loads(result.read_text()).get('descendants_reaped')
            complete = complete or (path.with_name('cancel.json').exists() and not path.with_name('started.json').exists())
            if row['boot'] == boot_id() and not complete:
                used.update(row['affinity'])
        pinned = json.loads(job['cpu_ids']) if job.get('cpu_ids') else []
        if pinned:
            allowed = os.sched_getaffinity(0)
            if len(pinned) != job['cpus'] or any(cpu not in allowed or cpu in used for cpu in pinned):
                raise RuntimeError('portable pinned CPU affinity allocation unavailable')
            selected_affinity = [int(cpu) for cpu in pinned]
        else:
            available = sorted(os.sched_getaffinity(0) - used)
            if len(available) < job['cpus']:
                raise RuntimeError('portable CPU affinity allocation unavailable')
            selected_affinity = available[:job['cpus']]
        directory = self.root / 'jobs' / job['id']
        atomic_json(directory / 'allocation.json', {'affinity': selected_affinity, 'boot': boot_id()})
        child = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()),
            '--state-dir', str(self.root), '_portable-run', job['id']],
            env=clean_environment(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        self.children.append(child)
        # Serialize launch acknowledgments so subsequent Jobs cannot reuse its CPUs.
        deadline = time.monotonic() + 5
        while self.inspect(job)['state'] == 'missing':
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('portable worker launch was not acknowledged')
            time.sleep(.02)

    def stop(self, job):
        directory = self.root / 'jobs' / job['id']
        with lock(directory / 'launch.lock'):
            atomic_json(directory / 'cancel.json', {'requested_at': now()})

    def cleanup(self, job):
        if self.inspect(job)['state'] == 'finished':
            return True
        directory = self.root / 'jobs' / job['id']
        with lock(directory / 'launch.lock'):
            return (directory / 'cancel.json').exists() and not (directory / 'started.json').exists()


def runtime_for(root, config):
    if config.get('runtime', 'systemd') == 'portable':
        return Portable(root)
    runtime = Systemd(root)
    runtime.pin_cpus = bool(config.get('pin_cpus', False))
    return runtime


def _systemd_available(*, pin_cpus=False):
    runtime = Systemd(Path('/'))
    runtime.pin_cpus = bool(pin_cpus)
    try:
        runtime.probe()
        return True
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def select_runtime(value='auto', *, pin_cpus=False):
    if value == 'auto':
        return 'systemd' if _systemd_available(pin_cpus=pin_cpus) else 'portable'
    if value not in {'systemd', 'portable'}:
        raise ValueError('Qrun runtime must be auto, systemd or portable')
    return value


def portable_run(root, identifier):
    if not re.fullmatch(r'qr-[a-f0-9]{64}', identifier):
        raise ValueError('invalid job identity')
    directory = root / 'jobs' / identifier
    with lock(directory / 'worker.lock', nonblocking=True):
        if (directory / 'result.json').exists():
            return 0
        subreaper()
        affinity = json.loads((directory / 'allocation.json').read_text())['affinity']
        request = json.loads((directory / 'run.json').read_text())
        os.sched_setaffinity(0, affinity)
        atomic_json(directory / 'worker.json', {**process_info(os.getpid()), 'boot': boot_id(), 'affinity': affinity})
        stopping = False
        def stop(*_args):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        process = None
        sampler = JobSampler(directory, 'portable')
        state, code, error = 'failed', None, None
        try:
            with lock(directory / 'launch.lock'):
                if stopping or (directory / 'cancel.json').exists():
                    state = 'cancelled'
                else:
                    atomic_json(directory / 'started.json', {'boot': boot_id(), 'started_at': now()})
                    process = spawn_script(directory, request)
            timeout = effective_timeout(request)
            deadline = time.monotonic() + timeout if timeout else None
            last_rss_check = 0.0
            grace_seconds = 2.0
            while process is not None:
                observed = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if observed:
                    code = observed.si_status if observed.si_code == os.CLD_EXITED else -observed.si_status
                    state = 'succeeded' if code == 0 else 'failed'
                    marker = Path(request['cwd']) / 'status.state'
                    if marker.is_file() and marker.read_text().strip() == 'timed_out':
                        state = 'timed_out'
                    break
                if stopping or (directory / 'cancel.json').exists():
                    state = 'cancelled'
                    break
                if deadline and time.monotonic() >= deadline:
                    state = 'timed_out'
                    break
                now_monotonic = time.monotonic()
                if now_monotonic - last_rss_check >= .5:
                    last_rss_check = now_monotonic
                    children = descendants(os.getpid())
                    sampler.sample(children)
                    if sum(row['rss'] for row in children) > request['resources']['memory_mb'] * 1048576:
                        error = 'sampled process-tree RSS exceeded memory reservation'
                        grace_seconds = 0.5
                        break
                time.sleep(.05)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            error = str(exc)
        finally:
            sampler.sample(force=True)
            # Send graceful SIGTERM before SIGKILL when terminating an active job.
            if process is not None and code is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                term_deadline = time.monotonic() + grace_seconds
                while time.monotonic() < term_deadline:
                    observed = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    if observed is not None:
                        code = observed.si_status if observed.si_code == os.CLD_EXITED else -observed.si_status
                        break
                    time.sleep(.05)
            # Kill only our unreaped direct children: their PIDs cannot be reused.
            # Detached/double-forked descendants become direct children as their
            # parents exit because this worker is a Linux child subreaper.
            reap_deadline = time.monotonic() + 15.0
            reaped = False
            while True:
                for row in descendants(os.getpid()):
                    if row['ppid'] != os.getpid():
                        continue
                    try:
                        observed = os.waitid(os.P_PID, row['pid'], os.WEXITED | os.WNOHANG | os.WNOWAIT)
                        if observed is None:
                            os.kill(row['pid'], signal.SIGKILL)
                        else:
                            os.waitpid(row['pid'], 0)
                    except ChildProcessError:
                        pass
                try:
                    observed = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                except ChildProcessError:
                    reaped = True
                    break
                if observed:
                    os.waitpid(observed.si_pid, 0)
                if time.monotonic() >= reap_deadline:
                    error = (error + '; ' if error else '') + 'descendant reaping timed out (uninterruptible process?)'
                    break
                time.sleep(.02)
            if process is not None:
                process.returncode = code if code is not None else -signal.SIGKILL
            sampler.sample(force=True, final=True)
            atomic_json(directory / 'result.json', {'state': state, 'exit_code': code, 'error': error,
                        'finished_at': now(), 'descendants_reaped': reaped})
        return 0 if state == 'succeeded' else 1


def request_action(request):
    if request.get('schema_version') != PROTOCOL:
        raise RequestError('unsupported protocol')
    action = request.get('action')
    if not isinstance(action, str):
        raise RequestError('action must be a string', code='invalid_arguments')
    return action


class LedgerQueries:
    """Same identity and status checks for the daemon and direct Queue users."""
    @staticmethod
    def fingerprint(request, *, legacy=False):
        keys = ('request_id', 'job_id', 'cwd', 'script', 'resources', 'queue', 'gres', 'timeout_seconds')
        if not legacy:
            keys += ('account', 'qos', 'constraint', 'extra_args')
        fields = {key: request.get(key) for key in keys}
        return hashlib.sha256(json.dumps(fields, sort_keys=True, allow_nan=False).encode()).hexdigest()

    def lookup(self, request):
        if not isinstance(request.get('request_id'), str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', request['request_id']):
            raise RequestError('invalid request identity', outcome='not_submitted')
        row = self.connection.execute('SELECT * FROM jobs WHERE request_id=?', (request.get('request_id'),)).fetchone()
        if row is None:
            return None
        job = dict(row)
        expected = self.fingerprint(request)
        if job['fingerprint'] != expected:
            # Identify the legacy format from the stored submission only. Even for
            # old rows, compare the incoming request using all current fields.
            try:
                original = json.loads(job['request'])
                matches = (isinstance(original, dict)
                           and job['fingerprint'] == self.fingerprint(original, legacy=True)
                           and self.fingerprint(original) == expected)
            except (TypeError, ValueError):
                matches = False
            if not matches:
                raise RequestError('request identity reused with different content')
        if request.get('scheduler_id', str(job['seq'])) not in (str(job['seq']), job['id']):
            raise RequestError('execution identity mismatch')
        return job

    def read(self, request):
        action = request['action']
        if action in READ_ACTIONS:
            return self.view().query(request)
        if action == 'probe':
            self.check_health()
            overview = self.view().query({"action": "overview"})
            cap = {'cpus': self.config['cpus'], 'memory_mb': self.config['memory_mb']}
            if self.config.get('gpus', 0) > 0:
                cap['gpus'] = self.config['gpus']
            return {'available': True, 'executor': 'qrun', 'capabilities': ['status_many', 'recover_fence'],
                    'runtime': self.config.get('runtime', 'systemd'),
                    'scheduling_policy': self.config.get('scheduling_policy', 'fifo'),
                    'reserve_after_seconds': self.config.get('reserve_after_seconds', 0),
                    'pin_cpus': bool(self.config.get('pin_cpus', False)),
                    'memory_enforcement': 'sampled-rss' if self.config.get('runtime') == 'portable' else 'cgroup',
                    'capacity': cap,
                    **({'gpu_probe': overview['gpu_probe']} if 'gpu_probe' in overview else {}),
                    'queue': overview}
        if action == 'status_many':
            requests = request.get('requests')
            if (not isinstance(requests, list) or not 1 <= len(requests) <= 256
                    or any(not isinstance(item, dict) or item.get('action') != 'status'
                           or item.get('schema_version') != PROTOCOL for item in requests)):
                raise RequestError('status_many requires 1–256 status requests', outcome='not_submitted')
            view = self.view()
            results = []
            for item in requests:
                try:
                    results.append(self.status(item, view))
                except (RequestError, OSError, ValueError, RuntimeError) as exc:
                    results.append({'error': {'code': getattr(exc, 'code', 'qrun_error'),
                        'message': str(exc), 'retryable': False, 'action_outcome': 'unknown'}})
            return {'results': results}
        if action == 'status':
            return self.status(request, self.view())
        raise RequestError('unsupported read action')

    def status(self, request, view):
        job = self.lookup(request)
        if job is None:
            raise RequestError('job not found; execution outcome is unknown')
        res_info = {'cpus': job['cpus'], 'memory_mb': job['memory_mb']}
        if job.get('gpus', 0) > 0:
            res_info['gpus'] = job['gpus']
        return {'scheduler_id': request.get('scheduler_id', str(job['seq'])), 'state': 'submitted' if job['state'] == 'starting' else
                'running' if job['state'] == 'stopping' else job['state'],
                'execution_finished': job['state'] in TERMINAL, 'exit_code': job['exit_code'],
                'started_at': job['started_at'], 'finished_at': job['finished_at'], 'error': job['error'],
                'diagnostics': {'executor': 'qrun', 'status_many': True, 'unit': job['unit'], 'cancel_requested': bool(job['cancel']),
                                'resources': res_info,
                                'usage': view.usage(job),
                                'wait_seconds': age(job['created_at'], job['started_at'] or job['finished_at']),
                                'wait_reason': view.waiting.get(job['id'])}}


class LedgerSnapshot(LedgerQueries):
    """Short-lived read transaction. No runtime commands or writer lock."""

    def __init__(self, queue, connection, health):
        self.root, self.config = queue.root, queue.config
        self.host = queue.host_sampler.value
        self.connection, self.health = connection, health

    def handle(self, request):
        self.action = request['action']
        self.connection.execute('BEGIN')
        return self.read(request)

    def check_health(self):
        self.health.check(self.config)

    def view(self):
        # Overviews only need reservations. Status also needs FIFO wait reasons.
        states = None
        sql = 'SELECT * FROM jobs'
        params = ()
        if self.action in {'probe', 'overview', 'resources', 'status', 'status_many'}:
            params = tuple(sorted(ACTIVE))
            if self.action in {'probe', 'overview', 'resources'}:
                states = dict(self.connection.execute('SELECT state, COUNT(*) FROM jobs GROUP BY state'))
            else:
                params += ('queued',)
            sql = ('SELECT id,seq,cpus,memory_mb,gpus,gpu_ids,cpu_ids,created_at,state FROM jobs '
                   'WHERE state IN (' + ','.join('?' for _ in params) + ')')
        rows = [dict(row) for row in self.connection.execute(sql + ' ORDER BY seq', params)]
        return QueueView(self.root, self.config, rows, online=True, states=states,
                         host=self.host, gpu_probe=self.health.gpu_sample(self.config))


class Queue(LedgerQueries):
    def __init__(self, root, *, runtime=None):
        self.root = private_root(root)
        self.config = json.loads((self.root / 'config.json').read_text())
        validate_pool(self.config)
        self.runtime = runtime or runtime_for(self.root, self.config)
        self.host_sampler = HostSampler()
        self.heartbeat_time = 0
        # One writer connection. Scheduling and administrative changes take
        # schedule_lock first. Submit, cancel and recovery need only the writer.
        self.stopping = False
        self.schedule_lock = threading.Lock()
        self.schedule_changed = threading.Event()
        self.writer = threading.RLock()
        self.connection = sqlite3.connect(self.root / 'queue.sqlite3', check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute('PRAGMA busy_timeout=5000')
        self.connection.execute('PRAGMA journal_mode=WAL')
        self.connection.execute('PRAGMA synchronous=FULL')
        self.connection.execute('''CREATE TABLE IF NOT EXISTS jobs (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL,
            request TEXT NOT NULL, state TEXT NOT NULL, cpus INTEGER NOT NULL,
            memory_mb INTEGER NOT NULL, gpus INTEGER NOT NULL DEFAULT 0,
            gpu_ids TEXT, cpu_ids TEXT, unit TEXT NOT NULL UNIQUE, boot TEXT,
            cancel INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            started_at TEXT, finished_at TEXT, exit_code INTEGER, error TEXT,
            cleaned INTEGER NOT NULL DEFAULT 0)''')
        columns = {row[1] for row in self.connection.execute('PRAGMA table_info(jobs)')}
        if 'gpus' not in columns:
            self.connection.execute('ALTER TABLE jobs ADD COLUMN gpus INTEGER NOT NULL DEFAULT 0')
        if 'gpu_ids' not in columns:
            self.connection.execute('ALTER TABLE jobs ADD COLUMN gpu_ids TEXT')
        if 'cpu_ids' not in columns:
            self.connection.execute('ALTER TABLE jobs ADD COLUMN cpu_ids TEXT')
        self.connection.execute('CREATE INDEX IF NOT EXISTS jobs_by_state ON jobs(state)')
        self.connection.execute('CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(seq) WHERE ' + PENDING_SQL)
        self.connection.commit()
        (self.root / 'jobs').mkdir(exist_ok=True, mode=0o700)

    def close(self):
        self.connection.close()

    def rows(self):
        with self.writer:
            return [dict(row) for row in self.connection.execute('SELECT * FROM jobs ORDER BY seq')]

    def active_and_queued_rows(self):
        with self.writer:
            return [dict(row) for row in self.connection.execute(
                'SELECT * FROM jobs WHERE ' + PENDING_SQL + ' ORDER BY seq')]

    def update(self, job, **values):
        with self.writer, self.connection:
            self.connection.execute('UPDATE jobs SET ' + ','.join(key + '=?' for key in values) + ' WHERE id=?',
                                    [*values.values(), job['id']])
        job.update(values)

    def directory(self, job):
        return self.root / 'jobs' / job['id']

    def terminal(self, job, state, code=None, error=None):
        self.update(job, state=state, exit_code=code, error=error, finished_at=now())

    def mark_unknown(self, job, error):
        if job['state'] != 'unknown' or job['error'] != error:
            self.update(job, state='unknown', error=error)

    def validate_request(self, request):
        if any(request.get(key) for key in ('queue', 'account', 'qos', 'constraint', 'gres', 'extra_args')):
            raise RequestError('Qrun does not support queue, account, qos, constraint, gres or extra_args', outcome='not_submitted')
        resources = request.get('resources', {})
        if not isinstance(resources, dict) or set(resources) - {'cpus', 'memory_mb', 'gpus', 'walltime'}:
            raise RequestError('Qrun supports CPU, memory, GPU and walltime only', outcome='not_submitted')
        for name in ('cpus', 'memory_mb'):
            if type(resources.get(name)) is not int or not 1 <= resources[name] <= self.config[name]:
                raise RequestError(name + ' must be explicit and within pool capacity', outcome='not_submitted')
        if 'gpus' in resources:
            pool_gpus = self.config.get('gpus', 0)
            if type(resources['gpus']) is not int or resources['gpus'] < 1 or resources['gpus'] > pool_gpus:
                raise RequestError('gpus must be positive and within pool GPU capacity', outcome='not_submitted')
        if 'walltime' in resources:
            walltime_to_seconds(resources['walltime'])
        timeout = request.get('timeout_seconds')
        if timeout is not None and (type(timeout) not in (int, float) or not 0 < timeout <= 31536000):
            raise RequestError('invalid timeout_seconds', outcome='not_submitted')
        cwd, script = Path(request.get('cwd', '')), Path(request.get('script', ''))
        roots = [Path(value).resolve() for value in self.config['work_roots']]
        if (not cwd.is_absolute() or not cwd.is_dir() or not script.is_absolute() or not script.is_file()
                or not any(cwd.resolve().is_relative_to(root) for root in roots)
                or not script.resolve().is_relative_to(cwd.resolve())
                or cwd.resolve().is_relative_to(self.root) or self.root.is_relative_to(cwd.resolve())):
            raise RequestError('job paths must be inside an allowed work root, outside queue state', outcome='not_submitted')
        return resources

    def by_number(self, request):
        key = str(request.get('identifier', ''))
        row = self.connection.execute('SELECT * FROM jobs WHERE seq=?', (key,)).fetchone()
        return resolve_job([dict(row)] if row else [], key)

    def handle(self, request, *, health=None):
        action = request_action(request)
        exclusive = action in {'configure', 'prune', 'resolve_job'}
        with self.schedule_lock if exclusive else nullcontext(), self.writer:
            return self._handle(request, action, health)

    def _handle(self, request, action, health):
        if action in SNAPSHOT_ACTIONS:
            return self.read(request)
        if action in {'pause', 'resume'}:
            atomic_json(self.root / 'control.json', {'paused': action == 'pause', 'changed_at': now()})
            if action == 'resume':
                self.schedule_changed.set()
            return self.view(health).query({'action': 'overview'})
        if action == 'configure':
            config = dict(self.config)
            for key in ('cpus', 'memory_mb', 'gpus', 'gpu_ids', 'scheduling_policy', 'reserve_after_seconds', 'pin_cpus'):
                if key in request:
                    config[key] = request[key]
            if 'gpus' in request and 'gpu_ids' not in request:
                if config['gpus'] == 0:
                    config.pop('gpu_ids', None)
                else:
                    config['gpu_ids'] = [str(i) for i in range(config['gpus'])]
            if request.get('add_work_roots') or request.get('remove_work_roots'):
                roots = list(config.get('work_roots', []))
                for path in request.get('add_work_roots') or []:
                    if path not in roots:
                        roots.append(path)
                for path in request.get('remove_work_roots') or []:
                    if path in roots:
                        roots.remove(path)
                config['work_roots'] = roots
            try:
                validate_pool(config)
                if config.get('runtime') == 'portable' and config['cpus'] > len(os.sched_getaffinity(0)):
                    raise ValueError('CPU capacity exceeds available CPU affinity')
                if config['memory_mb'] > self.host_sampler.sample()['memory_total_mb']:
                    raise ValueError('memory capacity exceeds host physical memory')
                for work in config['work_roots']:
                    directory = Path(work)
                    if directory.resolve().is_relative_to(self.root) or self.root.is_relative_to(directory.resolve()):
                        raise ValueError('work roots and queue state must not overlap')
                    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            except ValueError as exc:
                raise RequestError(str(exc), outcome='not_submitted', code='invalid_arguments') from exc
            if isinstance(self.runtime, Systemd) and config.get('pin_cpus') and not self.config.get('pin_cpus'):
                controllers = Path('/sys/fs/cgroup/cgroup.controllers')
                if not controllers.is_file() or 'cpuset' not in set(controllers.read_text().split()):
                    raise RequestError(
                        'pin_cpus requires cgroup v2 cpuset controller under systemd runtime',
                        outcome='not_submitted',
                        code='invalid_arguments',
                    )
            atomic_json(self.root / 'config.json', config)
            if isinstance(self.runtime, Systemd):
                self.runtime.pin_cpus = bool(config.get('pin_cpus', False))
            # Publish the config identity only after its runtime settings.
            self.config = config
            self.schedule_changed.set()
            return self.view(health).query({'action': 'overview'})
        if action == 'resolve_job':
            job = self.by_number(request)
            target_state = request.get('state', 'failed')
            force = bool(request.get('force', False))
            reason = request.get('reason') or 'manually resolved by operator'
            if target_state not in {'failed', 'cancelled'}:
                raise RequestError('resolve state must be failed or cancelled', outcome='not_submitted', code='invalid_arguments')
            if job['state'] in TERMINAL:
                return {'job': self.view().job(job, detail=True), 'resolved': False}
            if job['state'] != 'unknown' and not (force and job['state'] == 'stopping'):
                raise RequestError('only unknown jobs can be resolved (use --force for stopping)', outcome='not_submitted', code='invalid_arguments')
            if not force:
                try:
                    observed = self.runtime.inspect(job)
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    raise RequestError(
                        f'cannot verify job exited ({exc}); verify manually or pass --force',
                        outcome='not_submitted',
                    ) from exc
                if observed.get('state') == 'running':
                    raise RequestError('job is still running; stop it first or pass --force', outcome='not_submitted')
            directory = self.directory(job)
            directory.mkdir(mode=0o700, exist_ok=True)
            atomic_json(directory / 'result.json', {
                'state': target_state, 'exit_code': job.get('exit_code'), 'error': reason,
                'finished_at': now(), 'descendants_reaped': True, 'resolved': True})
            self.update(job, state=target_state, error=reason, finished_at=now(), cleaned=1)
            self.schedule_changed.set()
            return {'job': self.view().job(job, detail=True), 'resolved': True}
        if action == 'prune':
            keep_days = request.get('keep_days')
            keep_last = request.get('keep_last')
            if keep_days is not None and (type(keep_days) not in (int, float) or keep_days < 0):
                raise RequestError('keep_days must be nonnegative', outcome='not_submitted', code='invalid_arguments')
            if keep_last is not None and (type(keep_last) is not int or keep_last < 0):
                raise RequestError('keep_last must be a nonnegative integer', outcome='not_submitted', code='invalid_arguments')
            if keep_days is None and keep_last is None:
                raise RequestError('specify keep_days and/or keep_last', outcome='not_submitted', code='invalid_arguments')
            terminal_rows = [row for row in self.rows() if row['state'] in TERMINAL and row['cleaned']]
            # Keep small identity fences after ordinary log pruning without
            # counting them against keep_last for real completed jobs.
            prunable_rows = [row for row in terminal_rows if not json.loads(row['request']).get('_submission_fenced')]
            protected = set()
            if keep_last is not None and keep_last > 0:
                protected.update(row['id'] for row in prunable_rows[-keep_last:])
            to_remove = []
            for row in prunable_rows:
                if row['id'] in protected:
                    continue
                if keep_days is not None:
                    finished_age = age(row['finished_at'] or row['created_at'])
                    if finished_age is not None and finished_age < keep_days * 86400:
                        continue
                to_remove.append(row)
            with self.connection:
                for row in to_remove:
                    self.connection.execute('DELETE FROM jobs WHERE id=?', (row['id'],))
            for row in to_remove:
                shutil.rmtree(self.directory(row), ignore_errors=True)
            remaining = self.connection.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
            return {'pruned': len(to_remove), 'retained': remaining}
        if action == 'cancel_job':
            job = self.by_number(request)
            return self.handle({**json.loads(job['request']), 'action': 'cancel', 'scheduler_id': str(job['seq'])})
        job = self.lookup(request)
        if action == 'submit':
            if job:
                return {'scheduler_id': str(job['seq'])}
            resources = self.validate_request(request)
            identifier = 'qr-' + hashlib.sha256((str(self.root) + '\0' + request['request_id']).encode()).hexdigest()
            with self.connection:
                inserted = self.connection.execute('''INSERT INTO jobs
                    (id,request_id,fingerprint,request,state,cpus,memory_mb,gpus,unit,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)''', (identifier, request['request_id'], self.fingerprint(request),
                    json.dumps(request), 'queued', resources['cpus'], resources['memory_mb'],
                    resources.get('gpus', 0), 'coragent-qrun-' + identifier[3:] + '.service', now()))
            self.schedule_changed.set()
            return {'scheduler_id': str(inserted.lastrowid)}
        if action == 'recover':
            if 'fence_if_missing' in request and type(request['fence_if_missing']) is not bool:
                raise RequestError('fence_if_missing must be a boolean')
            if job is None and request.get('fence_if_missing'):
                # The single ledger writer serializes this fence with submit.
                # Keep it in the ordinary jobs table so even an older daemon
                # recognizes a delayed submit as the same terminal identity.
                resources = self.validate_request(request)
                identifier = 'qr-' + hashlib.sha256((str(self.root) + '\0' + request['request_id']).encode()).hexdigest()
                stamp = now()
                with self.connection:
                    inserted = self.connection.execute('''INSERT INTO jobs
                        (id,request_id,fingerprint,request,state,cpus,memory_mb,gpus,unit,
                         cancel,created_at,finished_at,error,cleaned)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (identifier, request['request_id'], self.fingerprint(request),
                         json.dumps({**{key: value for key, value in request.items() if key != 'fence_if_missing'},
                                     'action': 'submit', '_submission_fenced': True}),
                         'cancelled', resources['cpus'], resources['memory_mb'], resources.get('gpus', 0),
                         'coragent-qrun-' + identifier[3:] + '.service', 1, stamp, stamp,
                         'Submission was absent from the queue; original request fenced against late dispatch', 1))
                return {'found': True, 'scheduler_id': str(inserted.lastrowid), 'submission_fenced': True}
            return {'found': job is not None, **({'scheduler_id': str(job['seq'])} if job else {})}
        if job is None:
            raise RequestError('job not found; execution outcome is unknown')
        if action == 'cancel':
            if job['state'] not in TERMINAL:
                if job['state'] == 'queued':
                    self.update(job, cancel=1, state='cancelled', finished_at=now())
                    self.schedule_changed.set()
                else:
                    if not job['cancel']:
                        self.update(job, cancel=1)
                        self.schedule_changed.set()
                    # The launcher can be outside the writer while the request
                    # arrives. Fence a late wrapper before acknowledging cancel.
                    directory = self.directory(job)
                    directory.mkdir(mode=0o700, exist_ok=True)
                    with lock(directory / 'launch.lock'):
                        if not (directory / 'started.json').exists() and not (directory / 'cancel.json').exists():
                            atomic_json(directory / 'cancel.json', {'requested_at': now()})
            return {'scheduler_id': request.get('scheduler_id', str(job['seq'])), 'accepted': True}
        raise RequestError('unsupported action')

    def check_health(self):
        self.runtime.probe()

    def view(self, health=None):
        return QueueView(self.root, self.config, self.rows(), online=True, host=self.host_sampler.sample(),
                         gpu_probe=health.gpu_sample(self.config) if health else None)

    def reconcile(self, job, *, snapshot=None):
        directory = self.directory(job)
        if not job['started_at']:
            started = read_json(directory / 'started.json', {})
            if started.get('boot') == job['boot'] and started.get('started_at'):
                self.update(job, started_at=started['started_at'])
        result_path = directory / 'result.json'
        # System reboot proves the previous boot's units cannot still consume resources.
        if job['boot'] != boot_id():
            result = json.loads(result_path.read_text()) if result_path.exists() else None
            if result:
                self.terminal(job, result['state'], result['exit_code'], result.get('error'))
            else:
                self.terminal(job, 'failed', error='execution host restarted; job was not rerun')
            return
        native = (self.runtime.inspect(job) if snapshot is None else
                  self.runtime.inspect(job, snapshot=snapshot))
        # Inspection can observe a result published while it runs. Read it afterwards
        # so a finished worker cannot be failed using an earlier absence of evidence.
        result = json.loads(result_path.read_text()) if result_path.exists() else None
        if native['state'] == 'finished':
            if result:
                self.terminal(job, result['state'], result['exit_code'], result.get('error'))
            elif native.get('result') == 'timeout':
                self.terminal(job, 'timed_out', native.get('exit_code'))
            elif job['cancel']:
                self.terminal(job, 'cancelled', native.get('exit_code'))
            else:
                self.terminal(job, 'failed', native.get('exit_code'), 'execution ended without a durable result: ' + str(native.get('result')))
            return
        if native['state'] == 'missing':
            # Never infer success or free an uncertain allocation from a missing unit.
            if not job['cancel']:
                self.mark_unknown(job, 'unit unavailable; allocation retained')
        else:
            state = 'stopping' if job['cancel'] and job['state'] == 'stopping' else 'running'
            if job['state'] != state or job['error'] is not None or not job['started_at']:
                self.update(job, state=state, error=None, started_at=job['started_at'] or now())
            if result is not None:
                # The wrapper exited but a descendant escaped its process group.
                # Stop the entire cgroup before freeing the allocation.
                self.runtime.stop(job)
                return
        if job['cancel']:
            with lock(directory / 'launch.lock'):
                if not (directory / 'cancel.json').exists():
                    atomic_json(directory / 'cancel.json', {'requested_at': now()})
                never_started = not (directory / 'started.json').exists()
            if native['state'] == 'missing':
                if never_started:
                    # A late systemd launch must check this fence under the same lock.
                    self.terminal(job, 'cancelled')
                else:
                    # Do not loop unknown <-> stopping when a started unit/worker is gone.
                    self.mark_unknown(job, 'unit unavailable after start; allocation retained; run qrun resolve after verifying exit')
            else:
                self.runtime.stop(job)
                if job['state'] != 'stopping':
                    self.update(job, state='stopping')

    def tick(self):
        with self.schedule_lock:
            self._tick()

    def _still_queued(self, job):
        return self.connection.execute(
            "SELECT 1 FROM jobs WHERE seq=? AND state='queued' AND cancel=0", (job['seq'],)).fetchone()

    def _tick(self):
        jobs = self.active_and_queued_rows()
        snapshot = None
        if hasattr(self.runtime, 'unit_snapshot'):
            boot = boot_id()
            snapshot = self.runtime.unit_snapshot(
                [job['unit'] for job in jobs if job['state'] in ACTIVE and job['boot'] == boot])
        # Refresh cancellation intent once after slow batch observation.
        cancelled = set()
        if snapshot is not None and jobs:
            with self.writer:
                cancelled = {row[0] for row in self.connection.execute(
                    'SELECT seq FROM jobs WHERE cancel=1 AND (' + PENDING_SQL + ')')}
        for job in jobs:
            if job['state'] in ACTIVE:
                job['cancel'] = job['cancel'] or job['seq'] in cancelled
                try:
                    self.reconcile(job, snapshot=snapshot)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    self.mark_unknown(job, str(exc))
            if job['state'] in TERMINAL and not job['cleaned']:
                try:
                    if job['boot'] is None or job['boot'] != boot_id() or self.runtime.cleanup(job):
                        self.update(job, cleaned=1)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    pass  # Terminal evidence is already durable; retry cleanup next tick.
        rows = self.active_and_queued_rows()
        if time.monotonic() - self.heartbeat_time >= 1:
            with self.writer:
                host = self.host_sampler.sample()
            atomic_json(self.root / 'heartbeat.json', {'sampled_at': now(), 'host': host})
            self.heartbeat_time = time.monotonic()
        if self.stopping or read_control(self.root)['paused']:
            return
        active_ids = {job['id'] for job in rows if job['state'] in ACTIVE}
        pool_gpus = self.config.get('gpus', 0)
        _, _, ready_plans = plan_queue(self.config, rows, online=True, paused=False)
        for job, assigned_gpus, assigned_cpus in ready_plans:
            with self.writer:
                if self.stopping or read_control(self.root)['paused']:
                    return
                if not self._still_queued(job):
                    continue
            directory = self.directory(job)
            directory.mkdir(mode=0o700, exist_ok=True)
            run_payload = json.loads(job['request'])
            if pool_gpus > 0:
                run_payload['_assigned_gpu_ids'] = assigned_gpus
            if assigned_cpus:
                run_payload['_assigned_cpu_ids'] = assigned_cpus
            atomic_json(directory / 'run.json', run_payload)
            # Planning is speculative. Recheck under the same writer as cancel
            # and pause, then reserve durably before calling the slow runtime.
            with self.writer:
                if self.stopping or read_control(self.root)['paused']:
                    return
                if not self._still_queued(job):
                    continue
                self.update(job, state='starting', boot=boot_id(),
                            gpu_ids=json.dumps(assigned_gpus) if assigned_gpus else None,
                            cpu_ids=json.dumps(assigned_cpus) if assigned_cpus else None)
            active_ids.add(job['id'])
            try:
                if isinstance(self.runtime, Portable):
                    self.runtime.start(job, active_ids=active_ids)
                else:
                    self.runtime.start(job)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                self.mark_unknown(job, str(exc))


def validate_pool(config):
    if config.get('schema_version') != 'qrun-pool/1':
        raise ValueError('unsupported Qrun pool configuration')
    select_runtime(config.get('runtime', 'systemd'))
    policy = config.get('scheduling_policy', 'fifo')
    if policy not in {'fifo', 'fifo-skip-unfit', 'backfill'}:
        raise ValueError('scheduling_policy must be fifo, fifo-skip-unfit or backfill')
    reserve_after = config.get('reserve_after_seconds', 0)
    if type(reserve_after) not in (int, float) or reserve_after < 0:
        raise ValueError('reserve_after_seconds must be a nonnegative number')
    if 'pin_cpus' in config and type(config['pin_cpus']) is not bool:
        raise ValueError('pin_cpus must be a boolean')
    for key in ('cpus', 'memory_mb'):
        if type(config.get(key)) is not int or config[key] < 1:
            raise ValueError(key + ' must be a positive integer')
    gpus = config.get('gpus', 0)
    if type(gpus) is not int or gpus < 0:
        raise ValueError('gpus must be a nonnegative integer')
    if 'gpu_ids' in config and config['gpu_ids'] is not None:
        gpu_ids = config['gpu_ids']
        if (not isinstance(gpu_ids, list) or len(gpu_ids) != gpus or len(set(gpu_ids)) != gpus
                or any(not isinstance(item, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]+', item) for item in gpu_ids)):
            raise ValueError('gpu_ids must be a list of unique GPU identifiers matching gpus count')
    roots = config.get('work_roots')
    if not isinstance(roots, list) or not roots or any(not isinstance(p, str) or not p.startswith('/') or p == '/' or '..' in Path(p).parts for p in roots):
        raise ValueError('work_roots must contain dedicated absolute directories')


def socket_path(root):
    # Hash the canonical store, so path aliases share one daemon and short socket.
    config = root / 'config.json'
    if config.is_file() and json.loads(config.read_text()).get('runtime') == 'portable':
        return '\0qrun-' + str(os.getuid()) + '-' + hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    runtime_env = (os.environ.get('XDG_RUNTIME_DIR') or '').strip()
    runtime = Path(runtime_env or f'/run/user/{os.getuid()}')
    return runtime / ('qrun-' + hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:20] + '.sock')


def response(queue, request):
    try:
        return {'schema_version': PROTOCOL, **queue.handle(request)}
    except (RequestError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return {'schema_version': PROTOCOL, 'error': {'code': getattr(exc, 'code', 'qrun_error'), 'message': str(exc),
            'retryable': False, 'action_outcome': getattr(exc, 'outcome', 'unknown')}}


class RuntimeHealth:
    """Publish a complete sample at once. Readers never run native probes."""
    interval = 10
    max_age = 30

    def __init__(self, queue):
        self.config = queue.config
        self.gpu_probe = None
        self.error = None
        self.sampled = time.monotonic()
        try:
            queue.runtime.probe()
            if self.config.get('gpus', 0):
                self.gpu_probe = detect_gpus(self.config.get('gpu_ids'))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            self.error = str(exc) or type(exc).__name__

    def gpu_sample(self, config):
        if not config.get('gpus', 0):
            return None
        if self.config is config and self.gpu_probe is not None and time.monotonic() - self.sampled < self.max_age:
            return self.gpu_probe
        # Diagnostic views remain usable during a failed or pending refresh.
        return {'vendor': 'unknown', 'detected_count': None, 'nvidia_devices': [],
                'amd_render_devices': [], 'gpu_ids_valid': None,
                'warnings': [self.error or 'GPU sample unavailable or stale']}

    def check(self, config):
        if self.error:
            raise RuntimeError(self.error)
        if self.config is not config or time.monotonic() - self.sampled >= self.max_age:
            raise RuntimeError('Qrun runtime health sample is stale')


class QueueService:
    """RPC reads use WAL snapshots. Only the scheduler calls tick()."""

    def __init__(self, queue):
        self.queue = queue
        self.health = RuntimeHealth(queue)
        self.health.check(queue.config)
        queue.host_sampler.sample()
        self.stop = threading.Event()
        self.refresh = threading.Event()
        self.last_tick = time.monotonic()

    def schedule(self):
        while not self.stop.is_set() and not self.queue.stopping:
            self.queue.schedule_changed.clear()
            self.queue.tick()
            self.last_tick = time.monotonic()
            self.queue.schedule_changed.wait(.25)

    def sample(self):
        while not self.stop.is_set():
            self.refresh.wait(RuntimeHealth.interval)
            self.refresh.clear()
            if not self.stop.is_set():
                self.health = RuntimeHealth(self.queue)

    def handle(self, request):
        action = request_action(request)
        if action not in SNAPSHOT_ACTIONS:
            result = self.queue.handle(request, health=self.health)
            if action == 'configure':
                self.refresh.set()
            return result
        if action == 'probe' and time.monotonic() - self.last_tick >= RuntimeHealth.max_age:
            raise RuntimeError('Qrun scheduler heartbeat is stale')
        uri = (self.queue.root / 'queue.sqlite3').as_uri() + '?mode=ro'
        for _ in range(2):
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                snapshot = LedgerSnapshot(self.queue, connection, self.health)
                result = snapshot.handle(request)
                if snapshot.config is self.queue.config:
                    return result
        raise RuntimeError('Qrun configuration changed during query')


class QueueServer(socketserver.UnixStreamServer):
    # Bound accepted peers as well as running threads. Excess connections wait
    # in the kernel backlog, where clients can still retry before sending.
    request_queue_size = 128
    worker_count = 16

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(self.worker_count)
        self.workers = ThreadPoolExecutor(max_workers=self.worker_count, thread_name_prefix='qrun-rpc')
        super().__init__(*args, **kwargs)

    def get_request(self):
        # BaseServer treats an OSError here as a missed accept. Return to the
        # supervision loop periodically even when all RPC slots are occupied.
        if not self.slots.acquire(timeout=self.timeout if self.timeout is not None else .25):
            raise BlockingIOError(errno.EAGAIN, 'Qrun workers busy')
        try:
            return super().get_request()
        except BaseException:
            self.slots.release()
            raise

    def process_request(self, request, client_address):
        self.workers.submit(self.dispatch, request, client_address)

    def dispatch(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def shutdown_request(self, request):
        # Also covers rejected peers and failed worker submission in BaseServer.
        try:
            super().shutdown_request(request)
        finally:
            self.slots.release()

    def server_close(self):
        super().server_close()
        self.workers.shutdown(wait=True)


def read_message(peer):
    # Bound total read time even when a peer trickles bytes indefinitely.
    deadline = time.monotonic() + 5
    raw = bytearray()
    while len(raw) <= MAX_MESSAGE:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Qrun request timed out')
        peer.settimeout(remaining)
        chunk = peer.recv(min(65536, MAX_MESSAGE + 1 - len(raw)))
        data, newline, _ = chunk.partition(b'\n')
        raw.extend(data)
        if newline or not chunk:
            return json.loads(raw)
    raise ValueError('Qrun request too large')


def serve(root):
    root = private_root(root)
    with lock(root / 'daemon.lock', nonblocking=True), closing(Queue(root)) as queue:
        address = socket_path(root)
        service = QueueService(queue)
        def stop(*_):
            # Also suppress dispatch in a tick already waiting on observation.
            queue.stopping = True

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                if struct.unpack('3i', self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != os.getuid():
                    return
                try:
                    request = read_message(self.request)
                    self.request.settimeout(5)
                    if not isinstance(request, dict):
                        return
                    if request.get('action') == '_shutdown' and request.get('schema_version') == PROTOCOL:
                        stop()
                        answer = {'stopped': True}
                    else:
                        answer = response(service, request)
                    encoded = json.dumps(answer).encode() + b'\n'
                    if len(encoded) > MAX_MESSAGE:
                        encoded = json.dumps({'schema_version': PROTOCOL, 'error': {
                            'code': 'response_too_large', 'message': 'response too large; use a smaller page',
                            'retryable': False, 'action_outcome': 'unknown'}}).encode() + b'\n'
                    self.wfile.write(encoded)
                except (ValueError, OSError):
                    return

        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            atomic_json(root / 'daemon.pid', {**process_info(os.getpid()), 'boot': boot_id()})
            if isinstance(address, Path):
                address.unlink(missing_ok=True)
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix='qrun-background') as workers:
                with QueueServer(str(address), Handler) as server:
                    if isinstance(address, Path):
                        os.chmod(address, 0o600)
                    server.timeout = .25
                    try:
                        tasks = [workers.submit(service.schedule), workers.submit(service.sample)]
                        while not queue.stopping:
                            for task in tasks:
                                if task.done():
                                    task.result()  # Fail closed if a background loop failed.
                            server.handle_request()
                    finally:
                        queue.stopping = True
                        service.stop.set()
                        queue.schedule_changed.set()
                        service.refresh.set()
        finally:
            (root / 'daemon.pid').unlink(missing_ok=True)
            if isinstance(address, Path):
                address.unlink(missing_ok=True)
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def client(root, request, *, timeout=60):
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX) as connection:
        delay = .01
        while True:
            connection.settimeout(max(.001, deadline - time.monotonic()))
            try:
                connection.connect(str(socket_path(root)))
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                # A full Unix socket accept queue raises EAGAIN immediately.
                # Retry only before connecting: no request bytes were sent.
                if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK} and remaining > 0:
                    time.sleep(min(delay, remaining))
                    delay = min(.2, delay * 2)
                    continue
                raise QueryError({'code': 'qrun_connect_failed', 'message': str(exc),
                    'retryable': True,
                    'action_outcome': 'not_submitted' if request.get('action') == 'submit' else 'unknown'}) from exc
        connection.settimeout(max(.001, deadline - time.monotonic()))
        # After connection, never replay send/receive failures: the daemon may
        # already have committed the submission even if its reply was lost.
        connection.sendall(json.dumps(request).encode() + b'\n')
        with connection.makefile('rb') as stream:
            raw = stream.readline(MAX_MESSAGE + 1)
        if len(raw) > MAX_MESSAGE:
            raise ValueError('Qrun response too large')
        answer = json.loads(raw)
        if not isinstance(answer, dict):
            raise ValueError('Qrun response must be an object')
        return answer


def run_job(root, identifier):
    if not re.fullmatch(r'qr-[a-f0-9]{64}', identifier):
        raise ValueError('invalid job identity')
    directory = root / 'jobs' / identifier
    request = json.loads((directory / 'run.json').read_text())
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    process = None
    sampler = JobSampler(directory, 'systemd')
    initial_oom_kills = read_cgroup_oom_kills(sampler.group)
    state, code, error = 'failed', None, None
    try:
        with lock(directory / 'launch.lock'):
            if (directory / 'cancel.json').exists() or stopping:
                state = 'cancelled'
            else:
                # Record before spawning: absence plus a cancellation fence proves no execution.
                atomic_json(directory / 'started.json', {'boot': boot_id(), 'started_at': now()})
                process = spawn_script(directory, request)
        if process is not None:
            timeout = effective_timeout(request)
            deadline = time.monotonic() + timeout if timeout else None
            kill_at = None
            while True:
                sampler.sample()
                # Keep the group leader unreaped until descendants are killed;
                # otherwise a reused PID/PGID could target an unrelated process.
                observed = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if observed is not None:
                    code = observed.si_status if observed.si_code == os.CLD_EXITED else -observed.si_status
                    if stopping and state != 'timed_out':
                        state = 'cancelled'
                    break
                if kill_at is not None and time.monotonic() >= kill_at:
                    os.killpg(process.pid, signal.SIGKILL)
                elif kill_at is None and (stopping or (deadline and time.monotonic() >= deadline)):
                    state = 'cancelled' if stopping else 'timed_out'
                    os.killpg(process.pid, signal.SIGTERM)
                    kill_at = time.monotonic() + 2
                time.sleep(0.05)
            if state not in {'cancelled', 'timed_out'}:
                state = 'succeeded' if code == 0 else 'failed'
                current_oom_kills = read_cgroup_oom_kills(sampler.group)
                if (code != 0 and initial_oom_kills is not None and current_oom_kills is not None
                        and current_oom_kills > initial_oom_kills):
                    state = 'failed'
                    error = 'killed by cgroup memory limit (OOM)'
                marker = Path(request['cwd']) / 'status.state'
                if marker.is_file() and marker.read_text().strip() == 'timed_out':
                    state = 'timed_out'
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        error = str(exc)
    finally:
        sampler.sample(force=True)
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        sampler.sample(force=True, final=True)
        atomic_json(directory / 'result.json', {'state': state, 'exit_code': code, 'error': error, 'finished_at': now()})
    return 0 if state == 'succeeded' else 1


def initialize(root, cpus, memory_mb, work_roots, *, locked=False, runtime=None,
               gpus=0, gpu_ids=None, scheduling_policy=None, reserve_after_seconds=0, pin_cpus=False):
    root = private_root(root)
    config = {'schema_version': 'qrun-pool/1', 'cpus': cpus, 'memory_mb': memory_mb, 'work_roots': work_roots}
    if runtime is not None:
        config['runtime'] = select_runtime(runtime, pin_cpus=pin_cpus)
    if gpus:
        config['gpus'] = gpus
        config['gpu_ids'] = list(gpu_ids) if gpu_ids is not None else [str(i) for i in range(gpus)]
    elif gpu_ids:
        config['gpus'] = len(gpu_ids)
        config['gpu_ids'] = list(gpu_ids)
    if scheduling_policy is not None:
        config['scheduling_policy'] = scheduling_policy
    if reserve_after_seconds:
        config['reserve_after_seconds'] = reserve_after_seconds
    if pin_cpus:
        config['pin_cpus'] = True
    validate_pool(config)
    with (nullcontext() if locked else lock(root / 'daemon.lock', nonblocking=True)):
        path = root / 'config.json'
        if path.exists() and json.loads(path.read_text()) != config:
            raise ValueError('pool already configured; stop and drain it before explicit capacity maintenance')
        for work in work_roots:
            directory = Path(work)
            if directory.resolve().is_relative_to(root) or root.is_relative_to(directory.resolve()):
                raise ValueError('work roots and queue state must not overlap')
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(path, config)
    return config


def unit_text(root, executable):
    def quote(value):
        # systemd ExecStart syntax is not shell syntax.
        return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'
    command = ' '.join(quote(value) for value in ('/usr/bin/env', '-i',
        *[key + '=' + value for key, value in clean_environment().items()],
        sys.executable, '-B', executable, '--state-dir', root, 'serve'))
    return ('[Unit]\nDescription=Qrun durable job queue\n\n[Service]\nType=exec\n'
            'ExecStart=' + command + '\nRestart=on-failure\nRestartSec=2\nUMask=0077\n'
            'Environment=PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1\n'
            '\n[Install]\nWantedBy=default.target\n')


def handle_stdio(root):
    """One external request. The installed transport has no scheduler imports."""
    try:
        raw = sys.stdin.buffer.read(MAX_MESSAGE + 1)
        if len(raw) > MAX_MESSAGE:
            raise ValueError('Qrun request too large')
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError('Qrun request must be an object')
        answer = client(root, request)
    except (OSError, ValueError, RuntimeError) as exc:
        error = exc.error if isinstance(exc, QueryError) else {'code': 'qrun_unavailable',
            'message': str(exc), 'retryable': True, 'action_outcome': 'unknown'}
        answer = {'schema_version': PROTOCOL, 'error': error}
    print(json.dumps(answer))


def _handler_source():
    # Keep one implementation of the wire protocol in the single-file distribution.
    # Extract directly from __file__ so dynamic loaders without sys.modules still work.
    import ast
    source = Path(__file__).read_text(encoding='utf-8')
    nodes = {
        node.name: ast.get_source_segment(source, node)
        for node in ast.parse(source).body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
    }
    names = ('QueryError', 'socket_path', 'client', 'handle_stdio')
    if any(not nodes.get(name) for name in names):
        raise RuntimeError('cannot extract Qrun standalone handler transport')
    transport = '\n\n\n'.join(nodes[name] for name in names) + '\n'
    return ('import errno, hashlib, json, os, socket, sys, time\nfrom pathlib import Path\n'
            f'PROTOCOL = {PROTOCOL!r}\nMAX_MESSAGE = {MAX_MESSAGE}\n\n\n' + transport +
            '\nif len(sys.argv) == 4 and sys.argv[1] == "--state-dir" and sys.argv[3] == "handler":\n'
            '    os.umask(0o077)\n'
            '    handle_stdio(Path(sys.argv[2]).expanduser().resolve())\n'
            '    raise SystemExit(0)\n')


def _write_launcher(launcher, source):
    fd, name = tempfile.mkstemp(dir=launcher.parent, prefix='.handler-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(source)
            os.fchmod(fd, 0o700)
            stream.flush()
            os.fsync(fd)
        replace_durably(name, launcher)
    finally:
        Path(name).unlink(missing_ok=True)


def _write_stable_wrappers(root, *, strict_handler=False):
    launcher = root / 'handler.py'
    legacy = ('import json,os,sys\nfrom pathlib import Path\n'
              'p=Path(__file__).resolve().parent\n'
              'r=json.loads((p/"installation.json").read_text())\n'
              'os.execv(sys.executable,[sys.executable,"-B",r["program"],*sys.argv[1:]])\n')
    source = _handler_source() + legacy
    if launcher.is_symlink():
        raise ValueError('Qrun handler launcher changed outside the installer')
    if strict_handler and launcher.exists():
        previous = read_json(root / 'installation.json', {})
        current = launcher.read_bytes()
        if (current not in (source.encode(), legacy.encode())
                and hashlib.sha256(current).hexdigest() != previous.get('handler_sha256')):
            raise ValueError('Qrun handler launcher changed outside the installer')
    _write_launcher(launcher, source)
    bin_dir = root / 'bin'
    bin_dir.mkdir(exist_ok=True, mode=0o700)
    cli = bin_dir / 'qrun'
    cli_source = ('#!/bin/sh\n'
                  'exec ' + shlex.quote(sys.executable) + ' -B ' + shlex.quote(str(launcher))
                  + ' --state-dir ' + shlex.quote(str(root)) + ' "$@"\n')
    if not cli.is_symlink():
        cli.write_text(cli_source)
        cli.chmod(0o700)
    return launcher, cli


def _prune_old_programs(root, current_program):
    current = Path(current_program).resolve()
    for path in root.glob('qrun-*.py'):
        if path.is_file() and not path.is_symlink() and path.resolve() != current:
            path.unlink(missing_ok=True)


def install(root, cpus, memory_mb, work_roots, *, start=True, runtime=None,
            gpus=0, gpu_ids=None, scheduling_policy=None, reserve_after_seconds=0, pin_cpus=False):
    root = private_root(root)
    mode = select_runtime(runtime, pin_cpus=pin_cpus) if runtime is not None else 'systemd'
    with lock(root / 'daemon.lock', nonblocking=True):
        if start:
            check_service_manager(root, mode, pin_cpus=pin_cpus)
        record = _install_locked(root, cpus, memory_mb, work_roots, start=False,
                                 runtime=mode if runtime is not None else None,
                                 gpus=gpus, gpu_ids=gpu_ids, scheduling_policy=scheduling_policy,
                                 reserve_after_seconds=reserve_after_seconds, pin_cpus=pin_cpus)
    if start:
        activate(root, record)
    return record


def _install_locked(root, cpus, memory_mb, work_roots, *, start=True, owner=None, runtime=None,
                    gpus=0, gpu_ids=None, scheduling_policy=None, reserve_after_seconds=0, pin_cpus=False):
    """Explicit target-side installation. Never invoked implicitly by a Job."""
    root = private_root(root)
    manifest = root / 'installation.json'
    previous = json.loads(manifest.read_text()) if manifest.exists() else {}
    if previous.get('owner') and previous['owner'] != owner:
        raise ValueError('managed Qrun must be updated through its owning installer')
    config = initialize(root, cpus, memory_mb, work_roots, locked=True, runtime=runtime,
                        gpus=gpus, gpu_ids=gpu_ids, scheduling_policy=scheduling_policy,
                        reserve_after_seconds=reserve_after_seconds, pin_cpus=pin_cpus)
    mode = config.get('runtime', 'systemd')
    content = Path(__file__).read_bytes()
    binary = root / ('qrun-' + hashlib.sha256(content).hexdigest()[:20] + '.py')
    if binary.exists():
        if binary.is_symlink() or binary.read_bytes() != content:
            raise ValueError('installed Qrun code identity mismatch')
    else:
        with binary.open('xb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        binary.chmod(0o700)
    unit = 'coragent-qrun-queue-' + hashlib.sha256(str(root).encode()).hexdigest()[:20] + '.service'
    config_env = (os.environ.get('XDG_CONFIG_HOME') or '').strip()
    config_home = Path(config_env or (Path.home() / '.config'))
    directory = root if mode == 'portable' else config_home / 'systemd/user'
    directory.mkdir(parents=True, exist_ok=True)
    destination = root / 'service.json' if mode == 'portable' else directory / unit
    if destination.is_symlink() or (destination.exists() and previous.get('unit_path') != str(destination)):
        raise ValueError('refusing to overwrite an unowned systemd unit')
    destination.write_text(json.dumps({'runtime': mode, 'program': str(binary)}) if mode == 'portable' else unit_text(root, binary))
    launcher, cli = _write_stable_wrappers(root, strict_handler=bool(owner))
    record = {'unit': unit, 'unit_path': str(destination), 'program': str(binary),
              'cli': str(cli), 'handler_sha256': hashlib.sha256(launcher.read_bytes()).hexdigest(),
              'handler': [sys.executable, '-B', str(launcher), '--state-dir', str(root), 'handler'], 'runtime': mode}
    if owner:
        record.update(owner=owner, registered=start,
                      unit_sha256=hashlib.sha256(destination.read_bytes()).hexdigest())
    atomic_json(manifest, record)
    if not owner:
        _prune_old_programs(root, binary)
    return record


def _assert_drained_and_tick(root, action_label):
    if (root / 'queue.sqlite3').exists():
        queue = Queue(root)
        try:
            unfinished = [job for job in queue.active_and_queued_rows() if job['state'] not in TERMINAL]
            if unfinished:
                raise ValueError(f'Qrun has unfinished jobs; drain before {action_label}')
            queue.tick()
        finally:
            queue.close()


def _reinstall_from_config(root, config, *, owner=None, runtime=None):
    return _install_locked(
        root, config['cpus'], config['memory_mb'], config['work_roots'],
        start=False, owner=owner, runtime=runtime if runtime is not None else config.get('runtime'),
        gpus=config.get('gpus', 0), gpu_ids=config.get('gpu_ids'),
        scheduling_policy=config.get('scheduling_policy'),
        reserve_after_seconds=config.get('reserve_after_seconds', 0),
        pin_cpus=bool(config.get('pin_cpus', False)),
    )


def upgrade(root, *, start=True):
    """Upgrade a standalone Qrun pool in place while preserving its live config."""
    root = private_root(root)
    manifest = root / 'installation.json'
    if not manifest.exists() or not (root / 'config.json').exists():
        raise ValueError('no existing Qrun installation found at ' + str(root))
    previous = json.loads(manifest.read_text())
    if previous.get('owner'):
        raise ValueError('managed Qrun must be upgraded through its owning installer')
    config = json.loads((root / 'config.json').read_text())
    validate_pool(config)
    with lock(root / 'maintenance.lock', nonblocking=True):
        if daemon_locked(root):
            service_command(root, 'stop', previous['unit'])
        with lock(root / 'daemon.lock', nonblocking=True):
            _assert_drained_and_tick(root, 'upgrade')
            if start:
                mode = config.get('runtime', 'systemd')
                check_service_manager(root, mode, pin_cpus=bool(config.get('pin_cpus', False)))
            record = _reinstall_from_config(root, config)
        if start:
            activate(root, record)
        return record


def migrate_runtime(root, target_runtime, *, start=True):
    """Switch a drained standalone Qrun pool between portable and systemd."""
    root = private_root(root)
    if target_runtime not in {'auto', 'systemd', 'portable'}:
        raise ValueError('Qrun runtime must be auto, systemd or portable')
    manifest = root / 'installation.json'
    if not manifest.exists() or not (root / 'config.json').exists():
        raise ValueError('no existing Qrun installation found at ' + str(root))
    previous = json.loads(manifest.read_text())
    if previous.get('owner'):
        raise ValueError('managed Qrun runtime migration must be run after removing or re-provisioning the managed pool')
    config = json.loads((root / 'config.json').read_text())
    validate_pool(config)
    target_mode = select_runtime(target_runtime, pin_cpus=bool(config.get('pin_cpus', False)))
    current_mode = config.get('runtime', 'systemd')
    if current_mode == target_mode:
        return previous
    with lock(root / 'maintenance.lock', nonblocking=True):
        if daemon_locked(root):
            service_command(root, 'stop', previous['unit'])
        if current_mode == 'portable':
            portable_enabled(root, False)
        else:
            try:
                service_command(root, 'disable', previous['unit'])
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        with lock(root / 'daemon.lock', nonblocking=True):
            _assert_drained_and_tick(root, 'runtime migration')
            if start:
                check_service_manager(root, target_mode, pin_cpus=bool(config.get('pin_cpus', False)))
            Path(previous['unit_path']).unlink(missing_ok=True)
            config['runtime'] = target_mode
            atomic_json(root / 'config.json', config)
            record = _reinstall_from_config(root, config, runtime=target_mode)
        if start:
            activate(root, record)
        return record


def service_command(root, *arguments):
    config = root / 'config.json'
    if config.exists() and json.loads(config.read_text()).get('runtime') == 'portable':
        return portable_service(root, *arguments)
    result = Systemd(root).command(['systemctl', '--user', *arguments])
    if result.returncode:
        raise RuntimeError('Qrun service operation failed: ' + ' '.join(arguments[:1]))
    return result.stdout


def check_service_manager(root, mode='systemd', *, pin_cpus=False):
    if mode == 'portable':
        Portable(root).probe()
        _cron_probe()
        return
    runtime = Systemd(root)
    runtime.pin_cpus = bool(pin_cpus)
    runtime.probe()
    try:
        linger = runtime.command(['loginctl', 'show-user', str(os.getuid()), '--property=Linger', '--value'])
    except FileNotFoundError:
        linger = subprocess.CompletedProcess(['loginctl'], 1, '', '')
    if linger.returncode or linger.stdout.strip() != 'yes':
        raise ValueError('enable user lingering before installing Qrun: loginctl enable-linger ' + pwd.getpwuid(os.getuid()).pw_name)


def activate(root, record):
    service_command(root, 'daemon-reload')
    service_command(root, 'enable', '--now', record['unit'])
    deadline = time.monotonic() + 10
    while True:
        try:
            if client(root, {'schema_version': PROTOCOL, 'action': 'probe'}, timeout=1).get('available'):
                return
        except (OSError, ValueError, QueryError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError('Qrun service did not become ready')
        time.sleep(.05)


def cron_command(arguments, *, content=None):
    return subprocess.run(['crontab', *arguments], input=content, env={**clean_environment(), 'LC_ALL': 'C'},
                          capture_output=True, text=True, timeout=15)


def _cron_probe():
    """Probe user crontab access; treat a missing crontab binary as no-watchdog mode."""
    try:
        result = cron_command(['-l'])
    except FileNotFoundError:
        return None
    if result.returncode and 'no crontab for' not in result.stderr.lower():
        raise RuntimeError('portable Qrun requires an accessible user crontab')
    return result


def portable_enabled(root, enabled=None):
    """Change only this pool's cron lines; retain other user entries."""
    marker = '# coragent-qrun-' + hashlib.sha256(str(root).encode()).hexdigest()[:20]
    try:
        old = cron_command(['-l'])
    except FileNotFoundError:
        return False
    if old.returncode and 'no crontab for' not in old.stderr.lower():
        raise RuntimeError('cannot read user crontab')
    lines = old.stdout.splitlines() if old.returncode == 0 else []
    selected = [line for line in lines if line.endswith(marker)]
    if enabled is None:
        return bool(selected)
    retained = [line for line in lines if not line.endswith(marker)]
    if enabled:
        record = json.loads((root / 'installation.json').read_text())
        argv = [record['handler'][0], '-B', record['program'], '--state-dir', str(root), 'service', 'ensure']
        command = shlex.join(argv).replace('%', '\\%')
        if '\n' in command or '\r' in command:
            raise ValueError('invalid cron command path')
        retained.extend(prefix + ' ' + command + ' >/dev/null 2>&1 ' + marker for prefix in ('@reboot', '* * * * *'))
    content = '\n'.join(retained) + ('\n' if retained else '')
    if content != old.stdout:
        result = cron_command(['-'], content=content)
        if result.returncode:
            raise RuntimeError('cannot update Qrun user crontab')
    return enabled


def daemon_locked(root):
    try:
        with lock(root / 'daemon.lock', nonblocking=True):
            return False
    except BlockingIOError:
        return True


def _rotate_log(path, *, max_bytes=10 * 1024 * 1024, backups=3):
    path = Path(path)
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size < max_bytes:
            return
    except OSError:
        return
    for index in range(backups, 0, -1):
        source = path.with_name(f'{path.name}.{index}')
        if index == backups:
            source.unlink(missing_ok=True)
        elif source.exists():
            source.replace(path.with_name(f'{path.name}.{index + 1}'))
    path.replace(path.with_name(f'{path.name}.1'))


def portable_service(root, *arguments):
    operation = arguments[0]
    if operation == 'daemon-reload':
        return ''
    if operation == 'show':
        return ('ActiveState=' + ('active' if daemon_locked(root) else 'inactive') +
                '\nUnitFileState=' + ('enabled' if portable_enabled(root) else 'disabled'))
    if operation in {'enable', 'disable'}:
        portable_enabled(root, operation == 'enable')
        if '--now' not in arguments:
            return ''
        operation = 'start' if operation == 'enable' else 'stop'
    if operation == 'start':
        if not daemon_locked(root):
            record = json.loads((root / 'installation.json').read_text())
            if record.get('removed'):
                raise RuntimeError('Qrun installation was removed')
            log_path = root / 'daemon.log'
            _rotate_log(log_path)
            with log_path.open('ab') as output:
                child = subprocess.Popen([record['handler'][0], '-B', record['program'], '--state-dir', str(root), 'serve'],
                    env=clean_environment(), stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)
            DAEMON_CHILDREN[str(root)] = child
            deadline = time.monotonic() + 10
            while True:
                if daemon_locked(root):
                    try:
                        if client(root, {'schema_version': PROTOCOL, 'action': 'probe'}, timeout=.5).get('available'):
                            break
                    except (OSError, ValueError, QueryError):
                        pass
                if child.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('portable Qrun daemon did not start')
                time.sleep(.05)
        return ''
    if operation == 'stop':
        if daemon_locked(root):
            deadline = time.monotonic() + 10
            signaled_pid = None
            while daemon_locked(root):
                try:
                    client(root, {'schema_version': PROTOCOL, 'action': '_shutdown'}, timeout=1)
                except (OSError, ValueError, QueryError):
                    saved = read_json(root / 'daemon.pid')
                    if saved and saved.get('boot') == boot_id():
                        observed = process_info(saved['pid'])
                        if observed and observed['start'] == saved['start'] and signaled_pid != saved['pid']:
                            try:
                                os.kill(saved['pid'], signal.SIGTERM)
                                signaled_pid = saved['pid']
                            except ProcessLookupError:
                                pass
                    else:
                        child = DAEMON_CHILDREN.get(str(root))
                        if child and child.poll() is None and signaled_pid != child.pid:
                            child.terminate()
                            signaled_pid = child.pid
                if not daemon_locked(root):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('portable Qrun daemon did not stop')
                time.sleep(.05)
        child = DAEMON_CHILDREN.pop(str(root), None)
        if child:
            child.wait(timeout=5)
        return ''
    raise ValueError('unsupported portable service operation')


def owned_record(root, owner):
    """Validate ownership and the unit file before any service or data mutation."""
    manifest = root / 'installation.json'
    if manifest.is_symlink():
        raise ValueError('Qrun installation record cannot be a symlink')
    if not manifest.exists():
        unit = 'coragent-qrun-queue-' + hashlib.sha256(str(root).encode()).hexdigest()[:20] + '.service'
        destination = Path((os.environ.get('XDG_CONFIG_HOME') or '').strip() or (Path.home() / '.config')) / 'systemd/user' / unit
        if destination.exists() or destination.is_symlink():
            raise ValueError('Qrun unit exists without this installation ownership')
        if (root / 'config.json').exists():
            raise ValueError('Qrun pool already exists without this installation ownership')
        if any(path.name not in {'maintenance.lock', 'daemon.lock'} for path in root.iterdir()):
            raise ValueError('new managed Qrun state directory must be empty')
        return None
    record = json.loads(manifest.read_text())
    unit = 'coragent-qrun-queue-' + hashlib.sha256(str(root).encode()).hexdigest()[:20] + '.service'
    expected = (root / 'service.json' if record.get('runtime') == 'portable' else
                Path((os.environ.get('XDG_CONFIG_HOME') or '').strip() or (Path.home() / '.config')) / 'systemd/user' / unit)
    if record.get('owner') != owner or record.get('unit') != unit or record.get('unit_path') != str(expected):
        raise ValueError('Qrun pool is not owned by this installation and account')
    if expected.is_symlink() or (expected.exists() and hashlib.sha256(expected.read_bytes()).hexdigest() != record.get('unit_sha256')):
        raise ValueError('Qrun service definition changed outside the installer')
    if not expected.exists() and not record.get('removed'):
        raise ValueError('owned Qrun service definition is missing')
    return record


def _restore_files(root, snapshot):
    record = snapshot['record']
    if record:
        if record.get('removed'):
            Path(record['unit_path']).unlink(missing_ok=True)
        else:
            Path(record['unit_path']).write_text(snapshot['unit_text'])
        atomic_json(root / 'config.json', snapshot['config'])
        if snapshot.get('handler_source') is not None:
            _write_launcher(root / 'handler.py', snapshot['handler_source'])
        atomic_json(root / 'installation.json', record)
    else:
        if snapshot.get('unit_path'):
            Path(snapshot['unit_path']).unlink(missing_ok=True)
        manifest = root / 'installation.json'
        if not manifest.exists():
            (root / 'config.json').unlink(missing_ok=True)
            return
        record = json.loads(manifest.read_text())
        Path(record['unit_path']).unlink(missing_ok=True)
        record['removed'] = True
        atomic_json(root / 'installation.json', record)


def maintain(root, request):
    """Owned installation, drained upgrade, rollback and bounded uninstallation.

    The daemon is stopped before taking its writer lock. No ledger mutation is
    performed concurrently with serve(). Work roots are never deleted here.
    """
    owner = request.get('owner')
    if not isinstance(owner, str) or not re.fullmatch(r'coragent-[a-f0-9]{64}', owner):
        raise ValueError('invalid Qrun installation owner')
    operation = request.get('operation')
    if operation not in {'install', 'remove', 'restore', 'commit'}:
        raise ValueError('unsupported Qrun maintenance operation')
    if operation != 'install' and not Path(root).expanduser().exists():
        return {'removed': True, 'restored': False}
    root = private_root(root)
    if root == Path.home() or root in Path.home().parents:
        raise ValueError('Qrun requires a dedicated state directory')
    purge_root = False
    with lock(root / 'maintenance.lock', nonblocking=True):
        old = owned_record(root, owner)
        if operation != 'install' and old is None:
            return {'removed': True}
        if operation == 'restore' and not (root / 'maintenance-snapshot.json').exists():
            return {'restored': False}
        if operation == 'commit':
            (root / 'maintenance-snapshot.json').unlink(missing_ok=True)
            _prune_old_programs(root, old['program'])
            return {'committed': True}
        previous_config = json.loads((root / 'config.json').read_text()) if old else None
        want_pin_cpus = bool(request.get('pin_cpus', (previous_config or {}).get('pin_cpus', False)))
        mode = select_runtime(
            request.get('runtime', previous_config.get('runtime', 'systemd') if old else 'auto'),
            pin_cpus=want_pin_cpus,
        )
        if old and mode != previous_config.get('runtime', 'systemd'):
            raise ValueError('Qrun runtime cannot change for an existing pool')
        if operation == 'install' and request.get('start'):
            check_service_manager(root, mode, pin_cpus=want_pin_cpus)
        registered = bool(old and old.get('registered') and not old.get('removed'))
        active = enabled = False
        if registered:
            observation = service_command(root, 'show', old['unit'], '--property=ActiveState,UnitFileState')
            values = dict(line.split('=', 1) for line in observation.splitlines() if '=' in line)
            active = values.get('ActiveState') in {'active', 'activating', 'reloading'}
            enabled = values.get('UnitFileState') in {'enabled', 'enabled-runtime'}
        launcher = root / 'handler.py'
        if operation == 'install' and launcher.is_symlink():
            raise ValueError('Qrun handler launcher changed outside the installer')
        snapshot = {'record': old, 'active': active, 'enabled': enabled,
                    'handler_source': launcher.read_text() if old and operation == 'install' and launcher.is_file() else None,
                    'unit_text': Path(old['unit_path']).read_text() if old and not old.get('removed') else '',
                    'config': previous_config}
        unit = 'coragent-qrun-queue-' + hashlib.sha256(str(root).encode()).hexdigest()[:20] + '.service'
        snapshot['unit_path'] = str(root / 'service.json' if mode == 'portable' else
            Path((os.environ.get('XDG_CONFIG_HOME') or '').strip() or (Path.home() / '.config')) / 'systemd/user' / unit)
        # Durable recovery information exists even if the installer loses SSH.
        pending = root / 'maintenance-snapshot.json'
        if operation == 'install' and pending.exists():
            raise ValueError('unfinished Qrun installation; restore or commit the recorded operation first')
        mutated = activation_attempted = False
        try:
            if registered:
                service_command(root, 'stop', old['unit'])
            with lock(root / 'daemon.lock', nonblocking=True):
                queue = Queue(root) if (root / 'queue.sqlite3').exists() else None
                try:
                    jobs = queue.rows() if queue else []
                    unfinished = [job for job in jobs if job['state'] not in TERMINAL]
                    if unfinished and (operation == 'install' or not request.get('cancel_jobs')):
                        raise ValueError('Qrun has unfinished jobs; drain before upgrade or explicitly authorize cancellation for removal')
                    if unfinished:
                        for job in unfinished:
                            queue.handle({**json.loads(job['request']), 'action': 'cancel'})
                        deadline = time.monotonic() + 30
                        while any(job['state'] not in TERMINAL for job in queue.rows()):
                            queue.tick()
                            if time.monotonic() >= deadline:
                                raise RuntimeError('Qrun cancellation is unresolved; service and evidence retained')
                            time.sleep(.05)
                    if queue:
                        queue.tick()  # Remove terminal calculation units before releasing ownership.
                        if any(not job['cleaned'] for job in queue.rows()):
                            raise RuntimeError('Qrun calculation cleanup is unresolved')
                finally:
                    if queue:
                        queue.close()
                if operation == 'install':
                    config = {'schema_version': 'qrun-pool/1', 'cpus': request['cpus'],
                              'memory_mb': request['memory_mb'], 'work_roots': request['work_roots'], 'runtime': mode}
                    if request.get('gpus'):
                        config['gpus'] = request['gpus']
                        config['gpu_ids'] = request.get('gpu_ids') or [str(i) for i in range(request['gpus'])]
                    if request.get('scheduling_policy'):
                        config['scheduling_policy'] = request['scheduling_policy']
                    if request.get('reserve_after_seconds'):
                        config['reserve_after_seconds'] = request['reserve_after_seconds']
                    if request.get('pin_cpus'):
                        config['pin_cpus'] = True
                    if previous_config:
                        for key in ('cpus', 'memory_mb', 'gpus', 'gpu_ids', 'scheduling_policy', 'reserve_after_seconds', 'pin_cpus'):
                            if key in previous_config and key not in request.get('capacity_overrides', ['cpus', 'memory_mb']):
                                config[key] = previous_config[key]
                    validate_pool(config)
                    if mode == 'portable' and config['cpus'] > len(os.sched_getaffinity(0)):
                        raise ValueError('portable pool CPU capacity exceeds available CPU affinity')
                    atomic_json(pending, snapshot)
                    mutated = True
                    # Code upgrades still drain; online budget changes use configure.
                    atomic_json(root / 'config.json', config)
                    record = _reinstall_from_config(root, config, owner=owner, runtime=mode)
                    record.update(owner=owner, registered=bool(request.get('start')),
                                  unit_sha256=hashlib.sha256(Path(record['unit_path']).read_bytes()).hexdigest())
                    atomic_json(root / 'installation.json', record)
                elif operation == 'restore':
                    if registered:
                        service_command(root, 'disable', old['unit'])
                    mutated = True
                    saved = json.loads(pending.read_text()) if pending.exists() else snapshot
                    _restore_files(root, saved)
                    record = saved['record']
                else:
                    if registered:
                        service_command(root, 'disable', old['unit'])
                    mutated = True
                    Path(old['unit_path']).unlink(missing_ok=True)
                    record = {**old, 'removed': True}
                    atomic_json(root / 'installation.json', record)
            if operation == 'install':
                if request.get('start'):
                    activation_attempted = True
                    activate(root, record)
                elif registered:
                    service_command(root, 'disable', old['unit'])
                    service_command(root, 'daemon-reload')
                cap = {key: config[key] for key in ('cpus', 'memory_mb')}
                if config.get('gpus', 0) > 0:
                    cap['gpus'] = config['gpus']
                return {**record, 'capacity': cap, 'snapshot': True}
            if registered:
                service_command(root, 'daemon-reload')
            if operation == 'restore' and record and not record.get('removed'):
                if saved['enabled']:
                    service_command(root, 'enable', record['unit'])
                if saved['active']:
                    service_command(root, 'start', record['unit'])
            pending.unlink(missing_ok=True)
            if operation == 'remove' and request.get('purge'):
                purge_root = True
        except BaseException:
            if mutated:
                # Activation can fail after systemd accepted the start request.
                # Stop that daemon before restoring files it may be using.
                if activation_attempted:
                    for action_name in ('stop', 'disable'):
                        try:
                            service_command(root, action_name, record['unit'])
                        except (OSError, RuntimeError, subprocess.SubprocessError):
                            pass
                _restore_files(root, snapshot)
                if registered or activation_attempted:
                    try:
                        service_command(root, 'daemon-reload')
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
            if enabled:
                try:
                    service_command(root, 'enable', old['unit'])
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
            if active:
                try:
                    service_command(root, 'start', old['unit'])
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
            if mutated and operation == 'install':
                pending.unlink(missing_ok=True)
            raise
    # Release maintenance.lock before removing root so NFS does not fail on .nfs* files.
    if purge_root:
        shutil.rmtree(root)
    return {'removed': operation == 'remove', 'restored': operation == 'restore', 'state_retained': not request.get('purge')}


def printable(value):
    return ''.join(char if char in '\n\t' or char.isprintable() else '?' for char in str(value))


ANSI_RESET = '\033[0m'
ANSI_BOLD = '\033[1m'
ANSI_DIM = '\033[2m'
ANSI_RED = '\033[31m'
ANSI_GREEN = '\033[32m'
ANSI_YELLOW = '\033[33m'
ANSI_CYAN = '\033[36m'


def color_enabled(stream=None):
    """Return whether human-readable output should use ANSI emphasis."""
    stream = sys.stdout if stream is None else stream
    if os.environ.get('NO_COLOR') is not None or os.environ.get('TERM') == 'dumb':
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError):
        return False


def paint(value, color, *, enabled):
    text = str(value)
    return color + text + ANSI_RESET if enabled else text


def state_color(state):
    return {
        'succeeded': ANSI_GREEN,
        'running': ANSI_CYAN,
        'starting': ANSI_CYAN,
        'stopping': ANSI_YELLOW,
        'queued': ANSI_YELLOW,
        'cancelled': ANSI_YELLOW,
        'timed_out': ANSI_RED,
        'failed': ANSI_RED,
        'unknown': ANSI_RED,
    }.get(state, ANSI_DIM)


def cli_result(value, command):
    """Add CLI metadata without moving or renaming existing response fields."""
    return {**value, 'cli_version': CLI_VERSION, 'ok': True, 'command': command}


def cli_error(exc, command, *, code=None):
    if isinstance(exc, QueryError):
        error = dict(exc.error)
    else:
        error = {'code': code or getattr(exc, 'code', None) or (
            'state_unavailable' if isinstance(exc, (OSError, sqlite3.Error, json.JSONDecodeError)) else
            'invalid_arguments' if isinstance(exc, ValueError) else 'qrun_error'),
            'message': str(exc), 'retryable': False,
            'action_outcome': getattr(exc, 'outcome', 'unknown')}
    error.setdefault('code', 'qrun_error')
    error.setdefault('retryable', False)
    error.setdefault('action_outcome', 'unknown')
    error['recovery'] = {
        'invalid_arguments': 'Check qrun COMMAND --help and correct the arguments.',
        'job_not_found': 'Check the execution host, state directory and numeric job ID with jobs --json.',
        'state_unavailable': 'Check the state directory, installation and file permissions.',
        'response_too_large': 'Reduce jobs --limit or logs --bytes and query again.',
    }.get(error['code'], 'Read status/config/show before retrying a mutation; an unacknowledged operation may have applied.')
    return {'cli_version': CLI_VERSION, 'ok': False, 'command': command, 'error': error}


class CLIUsageError(ValueError):
    outcome = 'not_submitted'


class CLIParser(argparse.ArgumentParser):
    def error(self, message):
        raise CLIUsageError(message)


def display(value, *, as_json=False, color=None):
    if color is None:
        color = not as_json and color_enabled()
    if as_json:
        print(json.dumps(value, ensure_ascii=True), flush=True)
        return
    if not value.get('online', True):
        print(paint('OFFLINE — saved state only; last heartbeat: ' + str(value.get('last_heartbeat')),
                    ANSI_RED + ANSI_BOLD, enabled=color))
    if 'capacity' in value:
        mode = 'OFFLINE' if not value.get('online', True) else ('PAUSED' if value['paused'] else 'dispatching')
        mode_color = ANSI_RED if mode == 'OFFLINE' else (ANSI_YELLOW if value['paused'] else ANSI_GREEN)
        print('Qrun ' + paint(value['runtime'], ANSI_CYAN, enabled=color) + ' | ' +
              paint(mode, mode_color + (ANSI_BOLD if value['paused'] else ''), enabled=color))
        print(f"{'Resource':<12} {'Budget':>12} {'Reserved':>12} {'Free':>12} {'Over budget':>12}")
        resource_rows = [('cpus', 'CPU'), ('memory_mb', 'Memory MiB')]
        if 'gpus' in value['capacity']:
            resource_rows.append(('gpus', 'GPU'))
        for key, label in resource_rows:
            columns = []
            for name in ('capacity', 'reserved', 'free', 'overcommitted'):
                text = f"{value[name][key]:>13}"
                if name == 'overcommitted' and value[name][key]:
                    text = paint(text, ANSI_RED + ANSI_BOLD, enabled=color)
                elif name == 'free' and value[name][key]:
                    text = paint(text, ANSI_GREEN, enabled=color)
                columns.append(text)
            print(f"{label:<12}" + ''.join(columns))
        usage = value['job_usage']
        # Old daemons may not yet provide completeness-aware totals.
        complete = usage.get('complete', value.get('online', True) and not usage['missing_or_stale_jobs'])
        cpu = usage['cpu_cores'] if complete else '-'
        memory = usage['memory_mb'] if complete else '-'
        print(f"Job usage: {cpu} CPU cores, {memory} MiB RSS/current; " +
              paint(f"{usage['missing_or_stale_jobs']} missing/stale", ANSI_YELLOW,
                    enabled=color and bool(usage['missing_or_stale_jobs'])))
        host = value.get('host')
        if host:
            print(f"Host: {host['logical_cpus']} logical CPUs ({host['allowed_cpus']} allowed), "
                  f"busy {host['cpu_busy_percent']}%; available memory {host['memory_available_mb']} MiB")
        states = []
        for key, number in sorted(value['states'].items()):
            states.append(paint(f'{key}={number}', state_color(key), enabled=color))
        print('Jobs: ' + (', '.join(states) or 'none'))
        print('Memory enforcement: ' + value['memory_enforcement'])
    elif 'jobs' in value:
        print(f"{'ID':>6} {'STATE':<10} {'CPU':>4} {'MEM MiB':>8} {'CPU used':>8} {'RSS MiB':>9}  WAIT")
        for row in value['jobs']:
            usage = row['usage']
            measured = usage['available'] and not usage['stale']
            reason = row['wait_reason']
            wait = '' if reason is None else reason['code'] + (
                ' ' + reason['blocked_by'] if 'blocked_by' in reason else '')
            state = paint(f"{row['state']:<10}", state_color(row['state']), enabled=color)
            wait = paint(wait, ANSI_YELLOW, enabled=color) if wait else wait
            print(f"{row['id']:>6} {state} {row['cpus']:>4} {row['memory_mb']:>8} "
                  f"{usage.get('cpu_cores') if measured else '-':>8} {usage.get('memory_mb') if measured else '-':>9}  "
                  + wait)
        print(f"{len(value['jobs'])} shown / {value['total']} matching (offset {value['offset']})")
    elif 'job' in value:
        for key, item in value['job'].items():
            if key in {'seq', 'request_id', 'unit'}:
                continue
            rendered = printable(json.dumps(item, ensure_ascii=True) if isinstance(item, (dict, list)) else item)
            if key == 'state':
                rendered = paint(rendered, state_color(str(item)), enabled=color)
            elif key == 'error' and item:
                rendered = paint(rendered, ANSI_RED, enabled=color)
            elif key == 'wait_reason' and item:
                rendered = paint(rendered, ANSI_YELLOW, enabled=color)
            print(f'{key}: ' + rendered)
    elif value.get('accepted') is True and 'scheduler_id' in value:
        print(paint('Cancellation accepted for job ' + str(value['scheduler_id']) + '.', ANSI_YELLOW, enabled=color))
        print('This does not confirm termination. Check: qrun show ' + str(value['scheduler_id']))
    else:
        print(json.dumps(value, ensure_ascii=True))


def wait_for_job(root, identifier, *, timeout=None, interval=1.0):
    """Block until a Qrun job reaches a terminal state or timeout expires."""
    if timeout is not None and timeout <= 0:
        raise ValueError('timeout must be positive')
    deadline = time.monotonic() + timeout if timeout is not None else None
    while True:
        value = query(root, {'action': 'show', 'identifier': str(identifier)})
        job = value['job']
        if job['execution_finished']:
            return value, False
        if not value['online']:
            raise RuntimeError('Qrun daemon is offline; cannot wait for job ' + str(identifier))
        if deadline is not None and time.monotonic() >= deadline:
            return value, True
        sleep_for = interval if deadline is None else min(interval, max(0.05, deadline - time.monotonic()))
        time.sleep(sleep_for)


def submit_command(root, args):
    """Human-facing qrun sub entrypoint backed by the same idempotent submit protocol."""
    cwd = Path(args.chdir or os.getcwd()).expanduser().resolve()
    if not cwd.is_dir():
        raise ValueError('working directory does not exist: ' + str(cwd))
    command = list(args.command or [])
    if command and command[0] == '--':
        command = command[1:]
    if bool(args.script) == bool(command):
        raise ValueError('provide either --script PATH or a command after --')
    request_id = args.request_id or ('cli-' + os.urandom(8).hex())
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', request_id):
        raise ValueError('request id must match [A-Za-z0-9_.-]{1,200}')
    created_script = None
    if args.script:
        script = Path(args.script).expanduser()
        if not script.is_absolute():
            script = cwd / script
        script = script.resolve()
        if not script.is_file():
            raise ValueError('script does not exist: ' + str(script))
    else:
        # The inline script is named by request id and is never overwritten: a
        # repeated id must carry identical content, otherwise the daemon's
        # idempotent dedup would silently report another command's job.
        script = cwd / ('.qrun-sub-' + request_id + '.sh')
        body = ('#!/bin/sh\nset -eu\nexec ' + ' '.join(shlex.quote(arg) for arg in command) + '\n').encode()
        fd, tmp_name = tempfile.mkstemp(prefix='.qrun-sub-', dir=cwd)
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o700)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(tmp_path, script)
                created_script = script
            except FileExistsError:
                if script.is_symlink() or script.read_bytes() != body:
                    raise ValueError('request id ' + request_id + ' was already used for a different command') from None
        finally:
            tmp_path.unlink(missing_ok=True)
    memory_mb = parse_memory_mb(args.mem) if args.mem is not None else args.memory_mb
    resources = {'cpus': args.cpus, 'memory_mb': memory_mb}
    if args.gpus:
        resources['gpus'] = args.gpus
    if args.walltime:
        resources['walltime'] = args.walltime
    request = {
        'schema_version': PROTOCOL,
        'action': 'submit',
        'request_id': request_id,
        'cwd': str(cwd),
        'script': str(script),
        'resources': resources,
    }
    if args.timeout is not None:
        request['timeout_seconds'] = args.timeout
    try:
        reply = query(root, request)
    except QueryError as error:
        # Only a proven non-submission may discard the fresh inline script; an
        # unknown outcome means the daemon may already own it.
        if created_script is not None and error.error.get('action_outcome') == 'not_submitted':
            created_script.unlink(missing_ok=True)
        raise
    job_id = str(reply['scheduler_id'])
    if args.wait:
        waited, timed_out = wait_for_job(root, job_id, timeout=args.wait_timeout, interval=args.interval)
        payload = {'scheduler_id': job_id, 'request_id': request_id, 'script': str(script),
                   'timed_out': timed_out, **waited}
        if args.json:
            display(cli_result(payload, 'sub'), as_json=True)
        else:
            display(waited)
        if timed_out:
            return 124
        job = waited['job']
        if job['state'] == 'succeeded':
            return 0
        code = job.get('exit_code')
        return code if isinstance(code, int) and code != 0 else 1
    payload = {'scheduler_id': job_id, 'request_id': request_id, 'cwd': str(cwd),
               'script': str(script), 'resources': resources}
    if args.json:
        display(cli_result(payload, 'sub'), as_json=True)
    else:
        print(f'Submitted job {job_id} (request_id={request_id})')
    return 0


def operator_command(root, args):
    action = args.action
    if action == 'sub':
        return submit_command(root, args)
    if action == 'wait':
        waited, timed_out = wait_for_job(root, args.identifier, timeout=args.timeout, interval=args.interval)
        payload = {**waited, 'timed_out': timed_out}
        if args.json:
            display(cli_result(payload, 'wait'), as_json=True)
        else:
            display(waited)
        if timed_out:
            return 124
        job = waited['job']
        if job['state'] == 'succeeded':
            return 0
        code = job.get('exit_code')
        return code if isinstance(code, int) and code != 0 else 1
    if action == 'logs':
        request = {'action': 'logs', 'identifier': args.identifier, 'stream': args.stream, 'bytes': args.bytes}
        if args.offset is not None:
            request.update(offset=args.offset, identity=args.identity)
        while True:
            value = query(root, request)
            if not value['online'] and not args.json:
                print(paint('OFFLINE — retained log only.', ANSI_RED + ANSI_BOLD,
                            enabled=color_enabled(sys.stderr)), file=sys.stderr)
            if args.json:
                display(cli_result(value, action), as_json=True)
            else:
                print(printable(value['text']), end='', flush=True)
                if not value['available'] and (not args.follow or value['finished']):
                    print('No retained log for this job.', file=sys.stderr)
            if not args.follow or not value['online'] or (value['finished'] and value['eof']):
                break
            request.update(offset=value['offset'], identity=value['identity'])
            if value['eof']:
                time.sleep(args.interval)
        return
    if action == 'watch':
        count = 0
        while args.count is None or count < args.count:
            overview = query(root, {'action': 'overview'})
            jobs = query(root, {'action': 'jobs'})
            if args.json:
                display(cli_result({'overview': overview, 'jobs': jobs}, action), as_json=True)
            else:
                if sys.stdout.isatty() and os.environ.get('TERM') != 'dumb':
                    print('\033[2J\033[H', end='')
                display(overview)
                display(jobs)
            count += 1
            if args.count is None or count < args.count:
                time.sleep(args.interval)
        return
    request = {'action': {'status': 'overview', 'config': 'configure', 'cancel': 'cancel_job',
                          'resolve': 'resolve_job'}.get(action, action)}
    if action == 'config':
        for key in ('cpus', 'memory_mb', 'gpus'):
            if getattr(args, key, None) is not None:
                request[key] = getattr(args, key)
        if getattr(args, 'gpu_ids', None):
            request['gpu_ids'] = [item.strip() for item in args.gpu_ids.split(',') if item.strip()]
        if getattr(args, 'policy', None) is not None:
            request['scheduling_policy'] = args.policy
        if getattr(args, 'reserve_after_seconds', None) is not None:
            request['reserve_after_seconds'] = args.reserve_after_seconds
        if getattr(args, 'pin_cpus', None) is not None:
            request['pin_cpus'] = args.pin_cpus
        if getattr(args, 'add_work_root', None):
            request['add_work_roots'] = args.add_work_root
        if getattr(args, 'remove_work_root', None):
            request['remove_work_roots'] = args.remove_work_root
        if len(request) == 1:
            request['action'] = 'overview'
    if action in {'show', 'cancel', 'resolve'}:
        request['identifier'] = args.identifier
    if action == 'resolve':
        request.update(state=args.state, force=args.force, reason=args.reason)
    if action == 'prune':
        if args.keep_days is not None:
            request['keep_days'] = args.keep_days
        if args.keep_last is not None:
            request['keep_last'] = args.keep_last
    if action == 'jobs':
        request.update(states=args.state, all=args.all, limit=args.limit, offset=args.offset)
    value = query(root, request)
    display(cli_result(value, action) if args.json else value, as_json=args.json)
    return 0


CLI_COMMANDS = (
    ('Submit and wait', (
        ('sub', 'submit a script or command to the queue'),
        ('wait', 'block until a job reaches a terminal state'),
    )),
    ('Inspect jobs', (
        ('status', 'queue overview'),
        ('jobs', 'unfinished jobs; --all includes history'),
        ('list', 'legacy full ledger JSON export; use jobs for tables'),
        ('show', 'job details by numeric ID'),
        ('logs', 'tail retained output'),
        ('resources', 'budget, reservations and actual host/job usage'),
        ('watch', 'refresh resources and live jobs'),
    )),
    ('Control the queue', (
        ('pause', 'pause new dispatch; keep running jobs'),
        ('resume', 'resume dispatch'),
        ('cancel', 'request cancellation by numeric job ID'),
        ('resolve', 'manually resolve an unknown job and release its reservation'),
        ('prune', 'remove old completed jobs and logs from the ledger'),
        ('config', 'show or resize budget and scheduling policy without stopping jobs'),
    )),
    ('Installation and service', (
        ('install', 'install Qrun and its queue service on this host'),
        ('upgrade', 'upgrade a drained standalone Qrun pool in place'),
        ('migrate-runtime', 'switch a drained standalone pool between portable and systemd'),
        ('service', 'manage the installed queue daemon'),
        ('init', 'create a pool without starting services'),
        ('unit', 'print the systemd service definition'),
    )),
)


def cli_help(*, full=False):
    sections = []
    for title, entries in CLI_COMMANDS:
        sections.append(title + ':\n' + '\n'.join(f'  {name:<12} {description}' for name, description in entries))
    sections.append('Examples:\n  qrun jobs\n  qrun jobs --all --limit 20\n  qrun show 4\n  qrun watch')
    sections.append('Use qrun COMMAND --help for options. Query commands support --json.')
    sections.append('Use qrun --help-all for automation, protocol and internal entrypoints.')
    if full:
        sections.append('Automation:\n'
            '  qrun jobs --all --limit 20 --json\n'
            '  qrun show 4 --json\n'
            '  qrun watch --count 1 --json\n'
            '  qrun --state-dir /absolute/pool handler < request.json\n\n'
            'Operator JSON: qrun-cli/1 metadata; existing view fields stay at the top level.\n'
            'Exit codes: 0 success (including stale reads), 1 operation error, 2 usage error,\n'
            '130 interrupted JSON command. watch and logs --follow emit flushed JSON Lines.\n'
            'Read ok, online, stale and job_usage.complete; accepted cancellation is not termination.\n'
            'Follow next_offset until null; pages are live and may change between calls.\n'
            'list is the legacy unbounded array exception, with no freshness guarantee.')
        sections.append('Machine protocol:\n'
            '  handler       one coragent-external-job/1 JSON request on stdin\n'
            '                actions: probe, submit, recover, status, status_many, cancel; queue views/controls\n'
            '                unchanged protocol envelope; errors are JSON, exit status is 0\n'
            '                preserve request_id and request fields; recover after response loss\n\n'
            'Internal lifecycle (not job submission interfaces):\n'
            '  maintenance   installer-owned lifecycle request on stdin\n'
            '  serve         run the queue daemon in the foreground\n'
            '  _run          systemd worker entrypoint\n'
            '  _portable-run portable worker entrypoint\n\n'
            'See docs/QRUN.md or docs/QRUN.zh-CN.md for the machine contract.')
    return '\n\n'.join(sections)


def main(argv=None):
    if sys.version_info < (3, 11):
        print('Qrun requires Python 3.11 or newer', file=sys.stderr)
        return 1
    os.umask(0o077)
    argv = list(sys.argv[1:] if argv is None else argv)
    json_requested = '--json' in argv
    parser = CLIParser(prog='qrun', description='Qrun: a durable CPU/memory job queue for this host.',
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=cli_help(full='--help-all' in argv),
        usage='%(prog)s [-h] [--state-dir STATE_DIR] COMMAND ...')
    parser.add_argument('--help-all', action='help', help='show automation and internal entrypoint help')
    parser.add_argument('--state-dir', type=Path, default=Path.home() / '.local/state/coragent/qrun')
    commands = parser.add_subparsers(prog='qrun', dest='action', required=True, metavar='COMMAND', help=argparse.SUPPRESS)
    descriptions = dict(entry for _, entries in CLI_COMMANDS for entry in entries)

    def command_parser(name):
        return commands.add_parser(name, description=descriptions[name])

    init = command_parser('init')
    init.add_argument('--cpus', type=int, required=True)
    init.add_argument('--memory-mb', type=int, required=True)
    init.add_argument('--gpus', type=int, default=0)
    init.add_argument('--gpu-ids', help='comma-separated GPU identifiers for CUDA_VISIBLE_DEVICES/ROCR_VISIBLE_DEVICES')
    init.add_argument('--policy', choices=('fifo', 'fifo-skip-unfit', 'backfill'), default='fifo')
    init.add_argument('--reserve-after-seconds', type=float, default=0,
                      help='backfill anti-starvation threshold in seconds (0 disables)')
    init.add_argument('--pin-cpus', action='store_true', help='pin jobs to dedicated CPU cores via AllowedCPUs/affinity')
    init.add_argument('--work-root', action='append', required=True)
    init.add_argument('--runtime', choices=('auto', 'systemd', 'portable'), default='auto')
    installer = command_parser('install')
    installer.add_argument('--cpus', type=int, required=True)
    installer.add_argument('--memory-mb', type=int, required=True)
    installer.add_argument('--gpus', type=int, default=0)
    installer.add_argument('--gpu-ids', help='comma-separated GPU identifiers for CUDA_VISIBLE_DEVICES/ROCR_VISIBLE_DEVICES')
    installer.add_argument('--policy', choices=('fifo', 'fifo-skip-unfit', 'backfill'), default='fifo')
    installer.add_argument('--reserve-after-seconds', type=float, default=0,
                           help='backfill anti-starvation threshold in seconds (0 disables)')
    installer.add_argument('--pin-cpus', action='store_true', help='pin jobs to dedicated CPU cores via AllowedCPUs/affinity')
    installer.add_argument('--work-root', action='append', required=True)
    installer.add_argument('--no-start', action='store_true', help='write installation without contacting the service manager')
    installer.add_argument('--runtime', choices=('auto', 'systemd', 'portable'), default='auto')
    upgrader = command_parser('upgrade')
    upgrader.add_argument('--no-start', action='store_true', help='upgrade files without restarting the service')
    migrator = command_parser('migrate-runtime')
    migrator.add_argument('--to', required=True, choices=('systemd', 'portable'))
    migrator.add_argument('--no-start', action='store_true', help='migrate files without starting the service')
    service = command_parser('service')
    service.add_argument('operation', choices=('start', 'stop', 'status', 'ensure'))
    commands.add_parser('maintenance', help='installation-owned lifecycle request on stdin')
    commands.add_parser('handler', description='Read one coragent-external-job/1 JSON request from stdin; '
        'write one protocol response. See --help-all and the Qrun machine contract.')
    commands.add_parser('serve', help='run the persistent queue daemon')
    command_parser('unit')
    listing = command_parser('list')
    listing.add_argument('--json', action='store_true', help='explicit legacy JSON export (also the default)')
    for name in ('status', 'resources', 'pause', 'resume', 'config', 'jobs', 'show', 'logs', 'watch', 'prune'):
        command = command_parser(name)
        command.add_argument('--json', action='store_true')
        if name in {'show', 'logs'}:
            command.add_argument('identifier')
        if name == 'config':
            command.add_argument('--cpus', type=int)
            command.add_argument('--memory-mb', type=int)
            command.add_argument('--gpus', type=int)
            command.add_argument('--gpu-ids', help='comma-separated GPU identifiers')
            command.add_argument('--policy', choices=('fifo', 'fifo-skip-unfit', 'backfill'))
            command.add_argument('--reserve-after-seconds', type=float)
            pin_group = command.add_mutually_exclusive_group()
            pin_group.add_argument('--pin-cpus', dest='pin_cpus', action='store_true', default=None)
            pin_group.add_argument('--no-pin-cpus', dest='pin_cpus', action='store_false', default=None)
            command.add_argument('--add-work-root', action='append')
            command.add_argument('--remove-work-root', action='append')
        if name == 'prune':
            command.add_argument('--keep-days', type=float, help='prune terminal cleaned jobs older than N days')
            command.add_argument('--keep-last', type=int, help='retain at least the N most recent terminal jobs')
        if name == 'jobs':
            command.add_argument('--all', action='store_true', help='include history, newest first')
            command.add_argument('--state', action='append', choices=sorted(ACTIVE | TERMINAL | {'queued'}))
            command.add_argument('--limit', type=int, default=50)
            command.add_argument('--offset', type=int, default=0)
        if name == 'logs':
            command.add_argument('--stream', choices=('stdout', 'stderr'), default='stdout')
            command.add_argument('--bytes', type=int, default=16384, help='tail/chunk bytes, at most 65536')
            command.add_argument('--follow', '-f', action='store_true')
            command.add_argument('--offset', type=int, help='resume from a returned byte offset; pair with --identity')
            command.add_argument('--identity', help='file identity returned by an earlier logs --json response')
        if name in {'watch', 'logs'}:
            command.add_argument('--interval', type=float, default=2)
        if name == 'watch':
            command.add_argument('--count', type=int)
    sub = command_parser('sub')
    sub.add_argument('--cpus', type=int, default=1)
    sub.add_argument('--memory-mb', type=int, default=512)
    sub.add_argument('--mem', help='human-readable memory size, e.g. 512M or 4G (overrides --memory-mb)')
    sub.add_argument('--gpus', type=int, default=0)
    sub.add_argument('--timeout', type=float, help='execution timeout in seconds')
    sub.add_argument('--walltime', help='walltime limit in HH:MM:SS or seconds')
    sub.add_argument('--chdir', '--cwd', dest='chdir', help='working directory inside an allowed work_root')
    sub.add_argument('--script', help='existing script inside --chdir (alternative to -- COMMAND)')
    sub.add_argument('--request-id', help='explicit idempotent request identity')
    sub.add_argument('--wait', action='store_true', help='wait until the submitted job finishes')
    sub.add_argument('--wait-timeout', type=float, help='max seconds to wait when --wait is set')
    sub.add_argument('--interval', type=float, default=1.0)
    sub.add_argument('--json', action='store_true')
    sub.add_argument('command', nargs=argparse.REMAINDER, help='command to execute (prefix with --)')
    waiter = command_parser('wait')
    waiter.add_argument('identifier')
    waiter.add_argument('--timeout', type=float, help='max seconds to wait before returning exit code 124')
    waiter.add_argument('--interval', type=float, default=1.0)
    waiter.add_argument('--json', action='store_true')
    cancel = command_parser('cancel')
    cancel.add_argument('identifier')
    cancel.add_argument('--json', action='store_true')
    resolver = command_parser('resolve')
    resolver.add_argument('identifier')
    resolver.add_argument('--state', choices=('failed', 'cancelled'), default='failed')
    resolver.add_argument('--reason', default='manually resolved by operator')
    resolver.add_argument('--force', action='store_true')
    resolver.add_argument('--json', action='store_true')
    worker = commands.add_parser('_run', help=argparse.SUPPRESS)
    worker.add_argument('identifier')
    portable_worker = commands.add_parser('_portable-run', help=argparse.SUPPRESS)
    portable_worker.add_argument('identifier')
    try:
        args = parser.parse_args(argv)
    except CLIUsageError as exc:
        if json_requested:
            display(cli_error(exc, None, code='invalid_arguments'), as_json=True)
        else:
            parser.print_usage(sys.stderr)
            print('qrun: error: ' + str(exc), file=sys.stderr)
        return 2
    json_requested = getattr(args, 'json', False)
    try:
        root = args.state_dir.expanduser().resolve()
        if hasattr(args, 'interval') and not .2 <= args.interval <= 3600:
            raise ValueError('interval must be between 0.2 and 3600 seconds')
        if args.action == 'watch' and args.count is not None and args.count < 1:
            raise ValueError('count must be positive')
        if args.action in {'sub', 'wait', 'status', 'resources', 'jobs', 'show', 'logs', 'watch', 'pause', 'resume', 'config', 'cancel', 'resolve', 'prune'}:
            rc = operator_command(root, args)
            return rc if isinstance(rc, int) else 0
        elif args.action == 'maintenance':
            print(json.dumps(maintain(args.state_dir, json.load(sys.stdin))))
        elif args.action == 'init':
            gpu_ids = [item.strip() for item in args.gpu_ids.split(',') if item.strip()] if args.gpu_ids else None
            print(json.dumps(initialize(args.state_dir, args.cpus, args.memory_mb, args.work_root,
                                        runtime=args.runtime, gpus=args.gpus, gpu_ids=gpu_ids,
                                        scheduling_policy=args.policy,
                                        reserve_after_seconds=args.reserve_after_seconds,
                                        pin_cpus=args.pin_cpus)))
        elif args.action == 'install':
            gpu_ids = [item.strip() for item in args.gpu_ids.split(',') if item.strip()] if args.gpu_ids else None
            print(json.dumps(install(args.state_dir, args.cpus, args.memory_mb, args.work_root,
                                     start=not args.no_start, runtime=args.runtime, gpus=args.gpus,
                                     gpu_ids=gpu_ids, scheduling_policy=args.policy,
                                     reserve_after_seconds=args.reserve_after_seconds,
                                     pin_cpus=args.pin_cpus)))
        elif args.action == 'upgrade':
            print(json.dumps(upgrade(args.state_dir, start=not args.no_start)))
        elif args.action == 'migrate-runtime':
            print(json.dumps(migrate_runtime(args.state_dir, args.to, start=not args.no_start)))
        elif args.action == 'service':
            with lock(root / 'maintenance.lock', nonblocking=True):
                record = json.loads((root / 'installation.json').read_text())
                if args.operation == 'ensure':
                    if record.get('runtime') != 'portable' or record.get('removed') or not portable_enabled(root):
                        return 0
                    print(service_command(root, 'start', record['unit']))
                else:
                    print(service_command(root, 'show' if args.operation == 'status' else args.operation, record['unit']))
        elif args.action == 'unit':
            if json.loads((root / 'config.json').read_text()).get('runtime') == 'portable':
                raise ValueError('portable Qrun does not use a systemd unit; manage it with the service command')
            print(unit_text(root, Path(__file__).resolve()), end='')
        elif args.action == 'serve':
            serve(args.state_dir)
        elif args.action == '_run':
            return run_job(root, args.identifier)
        elif args.action == '_portable-run':
            return portable_run(root, args.identifier)
        elif args.action == 'list':
            connection = sqlite3.connect((root / 'queue.sqlite3').as_uri() + '?mode=ro', uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA busy_timeout=5000')
            try:
                # Legacy ledger export keeps its array format. Stream rows so
                # large histories do not require a second in-memory ledger.
                rows = connection.execute(
                    'SELECT CAST(seq AS TEXT) AS id,state,cpus,memory_mb,created_at,started_at,finished_at,error FROM jobs ORDER BY seq')
                sys.stdout.write('[')
                for index, row in enumerate(rows):
                    sys.stdout.write((', ' if index else '') + json.dumps(dict(row)))
                print(']')
            finally:
                connection.close()
        else:
            handle_stdio(root)
    except KeyboardInterrupt:
        if json_requested:
            display(cli_error(RuntimeError('Command interrupted; query state to determine whether an in-flight operation applied'),
                              args.action, code='interrupted'), as_json=True)
            return 130
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if json_requested:
            display(cli_error(exc, args.action), as_json=True)
            return 1
        print(paint(str(exc), ANSI_RED, enabled=color_enabled(sys.stderr)), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
