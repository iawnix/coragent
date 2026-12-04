"""Pure process settings shared by local supervisors and remote wrappers."""
from __future__ import annotations

import hashlib
import os
import pwd
from pathlib import PurePosixPath
import re

THREAD_VARIABLES = ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS')
ALLOCATION_VARIABLES = ('CORAGENT_JOB_CPUS', 'CORAGENT_JOB_MEMORY_MB')


def resource_environment(resources, *, overrides=None):
    """Allocation-derived defaults, respecting bounded explicit thread overrides."""
    cpus = resources.get('cpus')
    overrides = overrides or {}
    env = {}
    if cpus:
        env['CORAGENT_JOB_CPUS'] = str(cpus)
        for name in THREAD_VARIABLES:
            env[name] = str(overrides[name]) if name in overrides else str(cpus)
    if resources.get('memory_mb'):
        env['CORAGENT_JOB_MEMORY_MB'] = str(resources['memory_mb'])
    return env


def validate_resource_environment(resources, variables):
    cpus = resources.get('cpus')
    memory_mb = resources.get('memory_mb')
    expected_fixed = {
        **({'CORAGENT_JOB_CPUS': str(cpus)} if cpus else {}),
        **({'CORAGENT_JOB_MEMORY_MB': str(memory_mb)} if memory_mb else {}),
    }
    for name, expected in expected_fixed.items():
        if name in variables and variables[name] != expected:
            raise ValueError('job_resource_conflict: ' + name + ' differs from the job allocation; update the binding environment')
    if cpus:
        for name in THREAD_VARIABLES:
            if name not in variables:
                continue
            raw = variables[name]
            if not isinstance(raw, str) or not re.fullmatch(r'[1-9][0-9]*', raw) or int(raw) > cpus:
                raise ValueError(
                    f'job_resource_conflict: {name} must be a positive integer <= job CPU allocation ({cpus}); '
                    'update the binding environment'
                )


def minimum_environment(home=None):
    return {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1", **({"HOME": home} if home is not None else {})}


def validate_environment(variables):
    if any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
           or not isinstance(value, str) or '\0' in value for key, value in variables.items()):
        raise ValueError('invalid Job environment variable')


def job_process_environment(root, metadata, variables, *, home=None):
    validate_environment(variables)
    scratch_root = metadata.get('execution_binding', {}).get('binding', {}).get('scratch_root')
    scratch = str(PurePosixPath(scratch_root) / ('job-' + hashlib.sha256(str(root).encode()).hexdigest()[:32])
                  if scratch_root else PurePosixPath(root) / '.scratch')
    env = {**minimum_environment(home), 'TMPDIR': scratch}
    resources = metadata.get('resources', {})
    validate_resource_environment(resources, variables)
    env.update(resource_environment(resources, overrides=variables))
    env.update({key: value.replace('{scratch}', scratch) for key, value in variables.items()})
    return env, scratch


def supervisor_environment():
    """Clean environment for target probes; never forwards controller credentials."""
    return minimum_environment(pwd.getpwuid(os.getuid()).pw_dir)
