"""Resolve job requirements without importing scientific libraries or scheduling work."""
import copy
from pathlib import Path

from research_agent.foundation.plugins import load_verified_module
from research_agent.jobs.config_contract import binding_digest, resolve_binding
from research_agent.jobs.process_environment import validate_resource_environment


class ExecutionPreflightError(ValueError):
    """Keep the CLI diagnostic and the bridge's structured error in sync."""

    def __init__(self, code, message, **details):
        super().__init__(f'{code}: {message}')
        self.code = code
        self.details = details


def check_item_backend(item, actual):
    expected = item.get('backend')
    if not expected or actual == expected:
        return
    observed = f'backend {actual}' if actual else 'a raw command without an execution binding'
    item_id = item.get('id') or item.get('work_id')
    raise ExecutionPreflightError(
        'execution_item_backend_mismatch',
        f"Item {item_id} requires backend {expected}, got {observed}. "
        'Select a matching plan item or find a recipe with "$CORAGENT_PYTHON" -m '
        f"research_agent.application.executors --list --backend {expected}. "
        "Prepare with --output and pass request_file and request_sha256 to job_start.",
        execution_item_id=item_id, expected_backend=expected, actual_backend=actual,
    )


def check_staged_files(report, inputs):
    """Check plugin-declared files against Job destinations, including staged directories."""
    if not isinstance(report, dict) or 'required_input_files' not in report:
        return
    required = report['required_input_files']
    if not isinstance(required, list) or not all(isinstance(name, str) for name in required):
        raise ValueError('resource_contract_invalid: required_input_files must be a list of relative paths')
    if not required:
        return
    if not isinstance(inputs, list):
        raise ValueError('executor_inputs_invalid: inputs must be a list of objects')
    sources = {}
    for row in inputs:
        if (not isinstance(row, dict) or not isinstance(row.get('destination'), str)
                or not row['destination'] or not isinstance(row.get('source'), str) or not row['source']):
            raise ValueError('executor_inputs_invalid: each input needs non-empty source and destination strings')
        sources[Path(row['destination'])] = Path(row['source'])
    missing = []
    for name in required:
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or not path.parts:
            raise ValueError('executor_destination_invalid: use a relative Job path')
        for parent in (path, *path.parents):
            if parent not in sources:
                continue
            relative = path.relative_to(parent)
            if (not any(part == '__pycache__' or part.endswith('.pyc') for part in relative.parts)
                    and (sources[parent] / relative).is_file()):
                break
        else:
            missing.append(name)
    if missing:
        raise ExecutionPreflightError(
            'executor_dependency_missing',
            f"Missing required Job files: {missing!r}. Re-prepare with --dependency source=destination "
            "for each missing path before the runner's -- separator. --input-artifact alone does not "
            "map an Artifact to a requested filename.",
            missing_destinations=missing,
        )


def contract(base, descriptor):
    path = descriptor.get('resource_contract')
    if path is None:
        return None
    # Execute exactly the catalog-pinned bytes (never cached bytecode).
    return load_verified_module(base / path, descriptor['resources'][path], 'coragent_resource_contract')


def resolve(settings, target, backend, runtime, *, submission=None, requirements=None, defaults=None):
    requested = copy.deepcopy({} if submission is None else submission)
    # Validate the caller's unmerged object too: do not hide malformed requests.
    resolve_binding(settings, target, backend, runtime=runtime, requested=requested)
    configured = resolve_binding(settings, target, backend, runtime=runtime)
    fallback = {key: value for key, value in (defaults or {}).items() if key not in configured['submission']['resources']}
    requested['resources'] = {**fallback, **(requirements or {}), **requested.get('resources', {})}
    selected = resolve_binding(settings, target, backend, runtime=runtime, requested=requested)
    validate_resource_environment(selected['submission']['resources'], selected['binding'].get('environment', {}))
    return selected, {'configuration_sha256': binding_digest(configured), 'submission_request': requested}


def check_program(base, descriptor, arguments, inputs, resources):
    module = contract(base, descriptor)
    if module is None:
        return list(arguments), {'status': 'unverified', 'scope': 'program internal resource use'}
    normalized, report = module.prepare(descriptor, list(arguments), inputs, resources)
    if not isinstance(normalized, list) or any(not isinstance(arg, str) or '\0' in arg for arg in normalized):
        raise ValueError('resource_contract_arguments_invalid')
    return normalized, report
