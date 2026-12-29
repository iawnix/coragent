"""Public, standard-library-only contract for installation execution bindings."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import tomllib

NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
QUEUE_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}"
SITE_TOKEN_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}"
CONSTRAINT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.&|()\[\]:,*=-]{0,255}"
GRES_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.:,/-]{0,127}"
EXTRA_ARG_PATTERN = r"[^\n\r\0]{1,256}"
_RESERVED_LONG_EXTRA_FLAGS = frozenset({
    "--", "--parsable", "--comment", "--job-name", "--chdir",
    "--output", "--error", "--wrap", "--requeue", "--no-requeue", "--export",
    "--prolog", "--epilog", "--task-prolog", "--task-epilog", "--get-user-env", "--input",
})
_RESERVED_SHORT_EXTRA_FLAGS = frozenset({
    "-J", "-D", "-o", "-e", "-N", "-v", "-V", "-r", "-m", "-S", "-d", "-i",
})
_SCOPED_JOB_CONFIG = threading.local()
TIMEOUT_LIMITS = {"connect_timeout_seconds": 300, "command_timeout_seconds": 3600,
                  "transfer_timeout_seconds": 86400}
BACKEND_FIELDS = {"command", "python", "activation_script", "environment", "submission", "allowed_queues", "scratch_root"}


@contextmanager
def scoped_job_config(path):
    """Thread-local job.toml override for concurrent in-process acceptance workers."""
    previous = getattr(_SCOPED_JOB_CONFIG, "path", None)
    _SCOPED_JOB_CONFIG.path = Path(path).expanduser() if path is not None else None
    try:
        yield
    finally:
        _SCOPED_JOB_CONFIG.path = previous


def _keys(value, allowed, label):
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"{label} contains unsupported fields; use the current job.toml contract")


def _absolute(value, label):
    if (not isinstance(value, str) or not value.startswith('/') or value == '/'
            or any(char in value for char in '\n\r\0') or '..' in Path(value).parts):
        raise ValueError(f"{label} must be an absolute target path without traversal")


def _queues(value, label):
    if (not isinstance(value, list) or len(value) != len(set(value))
            or any(not isinstance(q, str) or not re.fullmatch(QUEUE_PATTERN, q) for q in value)):
        raise ValueError(f"{label} must be an array of unique queue names")


def validate_python(binding, label="python"):
    if not isinstance(binding, dict):
        raise ValueError(f"{label} must be a Python environment table; migrate legacy Python strings")
    manager = binding.get("manager")
    verification = binding.get("verification", "strict")
    if verification not in {"strict", "requirements"}:
        raise ValueError(f"{label}.verification must be strict or requirements")
    if manager == "custom":
        allowed = {"manager", "executable", "verification", "prefix"}
        if set(binding) - allowed or "executable" not in binding:
            raise ValueError(f"{label} with manager=custom requires executable and optional prefix/verification")
        if verification != "requirements":
            raise ValueError(f"{label} with manager=custom requires verification=requirements")
        _absolute(binding["executable"], f"{label}.executable")
        if "prefix" in binding:
            _absolute(binding["prefix"], f"{label}.prefix")
        return binding
    if manager != "conda":
        raise ValueError(f"{label}.manager must be conda or custom")
    if verification == "requirements":
        allowed = {"manager", "conda_executable", "prefix", "verification", "lock_ref"}
        required = {"manager", "conda_executable", "prefix", "verification"}
        if set(binding) - allowed or not required <= set(binding):
            raise ValueError(f"{label} with verification=requirements requires manager, conda_executable, prefix and verification")
        for field in ("conda_executable", "prefix"):
            _absolute(binding[field], f"{label}.{field}")
        if "lock_ref" in binding:
            _absolute(binding["lock_ref"], f"{label}.lock_ref")
        return binding
    allowed = {"manager", "conda_executable", "prefix", "lock_ref", "verification"}
    required = {"manager", "conda_executable", "prefix", "lock_ref"}
    if set(binding) - allowed or not required <= set(binding):
        raise ValueError(f"{label} requires manager, conda_executable, prefix and lock_ref; migrate legacy Python strings")
    for field in ("conda_executable", "prefix", "lock_ref"):
        _absolute(binding[field], f"{label}.{field}")
    if not isinstance(binding["lock_ref"], str) or not binding["lock_ref"].strip():
        raise ValueError(f"{label}.lock_ref must identify the installed dependency lock")
    return binding


# Handler executors are opaque operator/plugin identifiers. Scheduler-specific
# flags and semantics are validated by the external adapter, never by core.
CONNECTION_FIELDS = {"transport", "ssh_host", "ssh_config", *TIMEOUT_LIMITS}
SHARED_FIELDS = {"python", "bindings", "submission", "allowed_queues", "storage"}
ENTRY_FIELDS = {"executor", "adapter", "handler", "handler_environment", "cluster_name", "limits", *SHARED_FIELDS}
PLATFORM_FIELDS = {"display_name", "aliases", "enabled", "default_scheduler", "schedulers", *CONNECTION_FIELDS, *SHARED_FIELDS}
STORAGE_FIELDS = {"work_root", "scratch_root", "file_mode"}


class ExecutionConfig(dict):
    """Validated configuration and its derived adapter index, never a wire format."""


def target_identity(name):
    platform, entry = name.split("/")
    return {"platform": platform, "scheduler_entry": entry}


def target_key(identity):
    _keys(identity, {"platform", "scheduler_entry"}, "execution target")
    for field in ("platform", "scheduler_entry"):
        if not isinstance(identity.get(field), str) or not re.fullmatch(NAME_PATTERN, identity[field]):
            raise ValueError("execution_target_invalid: requires platform and scheduler_entry")
    return identity["platform"] + "/" + identity["scheduler_entry"]


def _merge(platform, entry):
    from copy import deepcopy
    platform, entry = deepcopy(platform), deepcopy(entry)
    result = {key: value for key, value in platform.items() if key in CONNECTION_FIELDS | SHARED_FIELDS}
    result.update(entry)
    if platform.get("allowed_queues") and entry.get("allowed_queues") and set(entry["allowed_queues"]) - set(platform["allowed_queues"]):
        raise ValueError("scheduler queues exceed platform permissions")
    for field in ("bindings", "storage"):
        result[field] = {**platform.get(field, {}), **entry.get(field, {})}
    if "submission" in platform or "submission" in entry:
        base, override = platform.get("submission", {}), entry.get("submission", {})
        result["submission"] = {**base, **override, "resources": {**base.get("resources", {}), **override.get("resources", {})}}
    result.update(result.pop("storage", {}))
    return result


def _validate_effective_target(name, target):
    executor = target.get('executor')
    if not isinstance(executor, str) or not re.fullmatch(NAME_PATTERN, executor):
        raise ValueError('executor must be a named external adapter')
    _keys(target, {"executor", "adapter", "transport", "file_mode", "work_root", "handler", "handler_environment",
                   "cluster_name", "ssh_host", "ssh_config", "submission", "bindings", "python",
                   "allowed_queues", "scratch_root", "platform", "scheduler_entry", "limits", *TIMEOUT_LIMITS}, f"execution.platforms.{name}")
    transport = target.get('transport')
    if transport not in {'local', 'ssh'}:
        raise ValueError('executor requires transport=local or transport=ssh')
    scope = 'remote' if transport == 'ssh' else 'local'
    for field, limit in TIMEOUT_LIMITS.items():
        if field in target and (type(target[field]) is not int or not 1 <= target[field] <= limit):
            raise ValueError(f"external target {field} must be between 1 and {limit}")
    if "ssh_config" in target:
        _absolute(target["ssh_config"], f"execution.platforms.{name}.ssh_config")
    if "allowed_queues" in target:
        _queues(target["allowed_queues"], f"execution.platforms.{name}.allowed_queues")
    if transport == "local" and {"ssh_host", "ssh_config"} & target.keys():
        raise ValueError("local transport does not use SSH settings")
    if transport == "ssh" and (not isinstance(target.get("ssh_host"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", target["ssh_host"])):
        raise ValueError("external ssh_host is invalid")
    if "cluster_name" in target and (not isinstance(target["cluster_name"], str) or not re.fullmatch(NAME_PATTERN, target["cluster_name"])):
        raise ValueError("external cluster_name is invalid")
    root = target.get("work_root")
    _absolute(root, f"execution.platforms.{name}.work_root")
    if target.get('file_mode', 'staged') not in ('staged', 'shared'):
        raise ValueError('external file_mode must be staged or shared')
    adapter = target.get('adapter')
    if adapter is not None and (not isinstance(adapter, str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9_]*', adapter)):
        raise ValueError('invalid adapter capability reference')
    if adapter is not None and transport == 'ssh' and (not target.get('handler') or target.get('handler') == ['plugin-adapter']):
        raise ValueError('remote adapter needs an explicit handler on the submission host')
    handler = target.get("handler", ['plugin-adapter'] if adapter else None)
    if not isinstance(handler, list) or not handler or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in handler):
        raise ValueError("external target requires a handler argv")
    variables = target.get("handler_environment", {})
    if not isinstance(variables, dict):
        raise ValueError("handler_environment must be a table")
    if any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or
           not isinstance(item, str) or '\0' in item for key, item in variables.items()):
        raise ValueError("handler_environment contains invalid variables")
    bindings = target.get("bindings", {})
    if not isinstance(bindings, dict):
        raise ValueError(f"execution.platforms.{name}.bindings must be a table")
    normalized = dict(target)
    normalized['handler'] = handler
    normalized.update({"kind": scope, "backends": bindings})
    if "scratch_root" in normalized:
        _absolute(normalized["scratch_root"], "storage.scratch_root")
    limits = normalized.get("limits", {})
    _keys(limits, {"max_in_flight", "cpus", "memory_mb", "gpus", "walltime"}, "scheduler limits")
    for key, limit in limits.items():
        if key == "walltime":
            walltime_seconds(limit)
        elif type(limit) is not int or limit < 1:
            raise ValueError("scheduler limits must be positive")
    return normalized


def _validate_execution_config(value):
    _keys(value, {"execution"}, "job config")
    execution = value.get("execution")
    _keys(execution, {"schema_version", "default_platform", "platforms"}, "execution")
    if execution.get("schema_version") != 2:
        raise ValueError("execution.schema_version must be 2; flat targets are not supported")
    platforms = execution.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        raise ValueError("execution.platforms must define named platforms")
    default = execution.get("default_platform")
    if default not in platforms:
        raise ValueError("execution.default_platform must name a configured platform")
    targets, names = {}, {}
    for name, platform in platforms.items():
        if not re.fullmatch(NAME_PATTERN, name):
            raise ValueError("invalid platform ID: " + name)
        _keys(platform, PLATFORM_FIELDS, "platform " + name)
        aliases = platform.get("aliases", [])
        if not isinstance(aliases, list):
            raise ValueError("platform aliases must be an array")
        for alias in [name, *aliases]:
            if not isinstance(alias, str) or not re.fullmatch(NAME_PATTERN, alias):
                raise ValueError("invalid platform alias")
            folded = alias.casefold()
            if folded in names and names[folded] != name:
                raise ValueError("platform_alias_ambiguous: " + alias)
            names[folded] = name
        if "display_name" in platform and (not isinstance(platform["display_name"], str) or not platform["display_name"].strip()):
            raise ValueError("platform display_name must be nonempty")
        if type(platform.get("enabled", True)) is not bool:
            raise ValueError("platform enabled must be boolean")
        if platform.get("transport") not in {"local", "ssh"}:
            raise ValueError("platform requires local or ssh transport")
        if platform["transport"] == "ssh":
            host = platform.get("ssh_host")
            if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", host):
                raise ValueError("platform ssh_host is invalid")
        elif {"ssh_host", "ssh_config"} & platform.keys():
            raise ValueError("local platform does not use SSH settings")
        _keys(platform.get("storage", {}), STORAGE_FIELDS, "platform storage")
        entries = platform.get("schedulers", {})
        if not isinstance(entries, dict):
            raise ValueError("platform schedulers must be a table")
        if platform.get("enabled", True) and platform.get("default_scheduler") not in entries:
            raise ValueError("enabled platform requires a configured default_scheduler")
        for entry, raw in entries.items():
            if not re.fullmatch(NAME_PATTERN, entry):
                raise ValueError("invalid scheduler entry ID")
            _keys(raw, ENTRY_FIELDS, "scheduler " + entry)
            _keys(raw.get("storage", {}), STORAGE_FIELDS, "scheduler storage")
            key = name + "/" + entry
            effective = _merge(platform, raw)
            effective.update(platform=name, scheduler_entry=entry)
            target = _validate_effective_target(key, effective)
            if platform.get("enabled", True):
                targets[key] = target
    if not platforms[default].get("enabled", True):
        raise ValueError("default platform must be enabled")
    settings = ExecutionConfig(execution=execution, targets=targets,
        default_target=default + "/" + platforms[default]["default_scheduler"])
    for name, target in targets.items():
        _validate_bindings(settings, name, target)
    return settings


def resolve_target(settings, requested=None, *, scheduler=None):
    """Resolve one structured platform/entry selection to an internal adapter key."""
    if requested is None:
        requested = {}
    _keys(requested, {"platform", "scheduler_entry"}, "execution target")
    platforms = settings["execution"]["platforms"]
    requested_platform = requested.get("platform", settings["execution"]["default_platform"])
    if not isinstance(requested_platform, str) or not requested_platform.strip():
        raise ValueError("execution_platform_unavailable: platform must be a non-empty string")
    matches = [name for name, platform in platforms.items()
               if requested_platform.casefold() in {name.casefold(), *(alias.casefold() for alias in platform.get("aliases", []))}]
    if len(matches) != 1 or not platforms[matches[0]].get("enabled", True):
        raise ValueError("execution_platform_unavailable: " + requested_platform)
    name = matches[0]
    entries = platforms[name]["schedulers"]
    candidates = [entry for entry in entries
                  if (not requested.get("scheduler_entry") or entry == requested["scheduler_entry"])
                  and (not scheduler or entries[entry]["executor"].casefold() == scheduler.casefold())]
    preferred = platforms[name]["default_scheduler"]
    if len(candidates) > 1 and preferred in candidates:
        candidates = [preferred]
    if len(candidates) != 1:
        raise ValueError("execution_scheduler_ambiguous_or_missing: " + name)
    return name + "/" + candidates[0]


def target_route_digest(settings, name):
    target = settings["targets"][name]
    keys = ("executor", "transport", "ssh_host", "ssh_config", "cluster_name", "work_root", "file_mode", "handler", "handler_environment", "adapter")
    return binding_digest({"target": target_identity(name), **{key: target.get(key) for key in keys}})


def resolve_selection(settings, requested=None, *, scheduler=None, source_text=None):
    if source_text:
        mentioned = {executor for executor in {target["executor"] for target in settings["targets"].values()} - {"external"}
                     if re.search(r"(?<![A-Za-z0-9_])" + re.escape(executor) + r"(?![A-Za-z0-9_])", source_text, re.I)}
        if len(mentioned) > 1:
            raise ValueError("execution_intent_ambiguous: quote one affirmative placement instruction")
        if mentioned:
            explicit = next(iter(mentioned))
            if scheduler and scheduler.casefold() != explicit:
                raise ValueError("execution_intent_conflict: scheduler differs from cited instruction")
            scheduler = explicit
    name = resolve_target(settings, requested, scheduler=scheduler)
    return {"target": target_identity(name), "executor": settings["targets"][name]["executor"],
            "route_digest": target_route_digest(settings, name),
            "selection_mode": "explicit" if requested or scheduler else "default"}


def bound_target(settings, requested=None, context=None):
    if not context:
        return resolve_target(settings, requested)
    if context.get("unselected"):
        raise ValueError("execution_item_required: bind the task with task_update bind_execution or select its execution plan item before preparation")
    selection = context["selection"]
    required = target_key(selection["target"])
    actual = resolve_target(settings, requested) if requested else required
    if actual != required:
        raise ValueError("execution_target_mismatch: request differs from the bound work item")
    if selection["route_digest"] != target_route_digest(settings, required):
        raise ValueError("execution_target_changed: rebind before preparing new work")
    return required


def configured_targets(settings):
    return settings["targets"]


def platform_catalog(settings):
    platforms = {}
    for name, platform in settings["execution"]["platforms"].items():
        entries = {}
        for entry, raw in platform.get("schedulers", {}).items():
            key = name + "/" + entry
            if key not in settings["targets"]:
                continue
            target = settings["targets"][key]
            entries[entry] = {"executor": target["executor"], "software": sorted(target["backends"]),
                "storage": {field: target[field] for field in STORAGE_FIELDS if field in target},
                "submission": target.get("submission", {}), "limits": target.get("limits", {}),
                "sources": {"bindings": {backend: "scheduler_entry" if backend in raw.get("bindings", {}) else "platform"
                                         for backend in target["backends"]},
                            "storage": {field: "scheduler_entry" if field in raw.get("storage", {}) else "platform"
                                        for field in STORAGE_FIELDS if field in target}}}
        platforms[name] = {"display_name": platform.get("display_name", name),
            "aliases": platform.get("aliases", []), "transport": platform["transport"],
            "enabled": platform.get("enabled", True), "default_scheduler": platform.get("default_scheduler"),
            "schedulers": entries}
    return {"default_platform": settings["execution"]["default_platform"], "platforms": platforms}


def default_target(settings):
    return settings["default_target"]


def _validate_bindings(value, name, target):
    if 'allowed_queues' in target:
        _queues(target['allowed_queues'], f"targets.{name}.allowed_queues")
    if "python" in target:
        validate_python(target["python"], f"targets.{name}.python")
    backends = target.get("backends", {})
    if not isinstance(backends, dict):
        raise ValueError(f"targets.{name}.backends must be a table")
    for backend, binding in backends.items():
        if not re.fullmatch(NAME_PATTERN, backend):
            raise ValueError(f"invalid backend name: {backend}")
        if not isinstance(binding, dict):
            raise ValueError(f"invalid backend binding: {backend}")
        _keys(binding, BACKEND_FIELDS, f"backend {backend}")
        if 'allowed_queues' in binding:
            _queues(binding['allowed_queues'], f"backend {backend}.allowed_queues")
            if target.get('allowed_queues') and set(binding['allowed_queues']) - set(target['allowed_queues']):
                raise ValueError(f"backend {backend} queues exceed target allowed_queues")
        env = binding.get('environment', {})
        if not isinstance(env, dict) or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
                or not isinstance(item, str) or '\0' in item for key, item in env.items()):
            raise ValueError(f"backend {backend}.environment is invalid")
        reserved_guard_vars = {"CORAGENT_BACKEND_COMMAND", "CORAGENT_BACKEND_COMMAND_ARGV"} & env.keys()
        if reserved_guard_vars:
            raise ValueError(f"backend {backend}.environment cannot set reserved guard variable(s): {', '.join(sorted(reserved_guard_vars))}")
        from research_agent.foundation.secrets import is_secret_key

        secret_vars = sorted(key for key in env if is_secret_key(key))
        if secret_vars:
            raise ValueError(f"backend {backend}.environment cannot contain secret variable(s): {', '.join(secret_vars)}")
        if "python" in binding:
            validate_python(binding["python"], f"targets.{name}.backends.{backend}.python")
        command = binding.get("command")
        if command is not None:
            argv = [command] if isinstance(command, str) else command
            if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x.strip() for x in argv):
                raise ValueError(f"backend {backend}.command must be a nonempty string or argv")
        elif "python" not in binding and "python" not in target:
            raise ValueError(f"backend {backend} requires command or an explicit python binding")
        for field in ('activation_script', 'scratch_root'):
            if field in binding:
                _absolute(binding[field], f"backend {backend}.{field}")
    if "submission" in target:
        resolve_submission(value, name)
    for backend, binding in backends.items():
        if "submission" in binding:
            resolve_submission(value, name, backend)


def configuration_document(settings):
    """Publish installer changes into the single platform configuration document."""
    import copy
    document = {"execution": copy.deepcopy(settings["execution"])}
    for name, target in settings["targets"].items():
        identity = target_identity(name)
        platform = document["execution"]["platforms"][identity["platform"]]
        entry = platform["schedulers"][identity["scheduler_entry"]]
        baseline = _merge(platform, entry)
        for field in ENTRY_FIELDS - {"storage", "bindings"}:
            if field in target and target[field] != baseline.get(field):
                entry[field] = copy.deepcopy(target[field])
        for backend, binding in target.get("backends", {}).items():
            if binding != baseline.get("bindings", {}).get(backend):
                entry.setdefault("bindings", {})[backend] = copy.deepcopy(binding)
        for field in STORAGE_FIELDS:
            if field in target and target[field] != baseline.get(field):
                entry.setdefault("storage", {})[field] = target[field]
    return document


def validate_job_config(value):
    if isinstance(value, ExecutionConfig):
        return value
    return _validate_execution_config(value)


def _check_execution_status(candidate: Path) -> None:
    if candidate.name != "job.toml":
        return
    status_path = candidate.parent / "configuration-status.json"
    if not status_path.exists() and not status_path.is_symlink():
        return
    if status_path.is_symlink() or not status_path.is_file():
        raise ValueError("execution_configuration_invalid: generated/configuration-status.json must be a regular file")
    try:
        document = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("execution_configuration_invalid: generated/configuration-status.json is unreadable or corrupt") from exc
    if not isinstance(document, dict):
        raise ValueError("execution_configuration_invalid: generated/configuration-status.json must be a JSON object")
    execution = document.get("execution")
    if isinstance(execution, dict) and execution.get("state") == "invalid":
        raise ValueError("execution_configuration_invalid: check config.toml and generated/configuration-status.json")


def resolve_job_config_path(path=None, *, required=True):
    """Resolve the active execution job.toml from one canonical source.

    Precedence:
      1. Explicit caller path, thread-scoped override, or CORAGENT_JOB_CONFIG
         (when distinct from CORAGENT_JOB_CONFIG_DEFAULT).
      2. Installation default CORAGENT_JOB_CONFIG_DEFAULT (hot-loaded when materialized).
    """
    default_env = (os.environ.get("CORAGENT_JOB_CONFIG_DEFAULT") or "").strip()
    configured = path if (isinstance(path, Path) or (isinstance(path, str) and path.strip())) else None
    if configured is None:
        scoped = getattr(_SCOPED_JOB_CONFIG, "path", None)
        if scoped is not None:
            configured = scoped
    if configured is None:
        env_configured = (os.environ.get("CORAGENT_JOB_CONFIG") or "").strip()
        if env_configured and env_configured != default_env:
            configured = env_configured
    if configured is not None:
        candidate = Path(configured).expanduser()
        if candidate.is_symlink():
            raise ValueError(f"job configuration cannot be a symlink: {candidate}")
        _check_execution_status(candidate)
        if not candidate.is_file():
            if required:
                raise ValueError(f"explicit job configuration is missing: {candidate}")
            return None
        return candidate
    if default_env:
        candidate = Path(default_env).expanduser()
        if candidate.is_symlink():
            raise ValueError(f"job configuration cannot be a symlink: {candidate}")
        _check_execution_status(candidate)
        if candidate.is_file():
            return candidate
    if required:
        raise ValueError("job_config_required: configure the installation job.toml explicitly")
    return None


def load_job_config(path):
    with Path(path).expanduser().open("rb") as handle:
        return validate_job_config(tomllib.load(handle))


def validate_catalog_bindings(settings, catalogs):
    """Bootstrap binding checks without importing runtime dependencies."""
    settings = validate_job_config(settings)
    results = {}
    for name, target in settings['targets'].items():
        results[name] = {}
        for catalog in catalogs:
            for kind in ('executors', 'validators'):
                for entry in catalog.get(kind, []):
                    backend = entry['backend']
                    key = kind + ':' + entry['id'] + '@' + entry['version']
                    if backend not in target.get('backends', {}):
                        results[name][key] = {'status': 'not_configured', 'backend': backend}
                        continue
                    selected = resolve_binding(settings, name, backend,
                        runtime='python' if kind == 'validators' else entry['runtime'])
                    needs_command = any(token in entry.get('argv', []) for token in ('{command}', '{executable}'))
                    if bool(selected['binding'].get('command')) != needs_command:
                        raise ValueError('execution_binding_command_mismatch: ' + name + '/' + key)
                    results[name][key] = {'status': 'configuration_validated', 'backend': backend,
                                          'environment_evidence': None}
    return results


def resolve_python(config, environment, backend):
    target = config["targets"][environment]
    binding = target.get("backends", {}).get(backend, {}).get("python", target.get("python"))
    if binding is None:
        raise ValueError(f"python_binding_missing: configure targets.{environment}.python or backends.{backend}.python as a Conda environment")
    return validate_python(binding)


def python_command(binding):
    validate_python(binding)
    if binding["manager"] == "custom":
        return ["env", "-u", "PYTHONHOME", "-u", "PYTHONPATH", "PYTHONNOUSERSITE=1", binding["executable"]]
    # env -u applies before Conda itself; inherited host PYTHONPATH must not
    # contaminate either Conda or the selected target interpreter.
    return ["env", "-u", "PYTHONHOME", "-u", "PYTHONPATH", "PYTHONNOUSERSITE=1",
            binding["conda_executable"], "run", "--no-capture-output", "-p", binding["prefix"], "python"]


def binding_digest(value):
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def resolve_binding(config, environment, backend, *, runtime, requested=None):
    """Select only the configuration that can affect this execution."""
    if runtime not in {"python", "native"}:
        raise ValueError("execution_runtime_invalid")
    if environment not in config["targets"]:
        raise ValueError("execution_environment_not_configured")
    target = config["targets"][environment]
    binding = target.get("backends", {}).get(backend)
    if binding is None:
        raise ValueError("executor_binding_missing: configure the selected environment backend " + str(backend))
    binding = {**({"scratch_root": target["scratch_root"]} if "scratch_root" in target else {}), **binding}
    python = resolve_python(config, environment, backend) if runtime == "python" else None
    return {"environment": environment, "kind": target["kind"], "backend": backend,
            "runtime": runtime, "binding": binding, "python": python,
            "submission": resolve_submission(config, environment, backend, requested=requested),
            "executor": target["executor"], "transport": target["transport"],
            **{key: target[key] for key in ("ssh_host", "work_root") if key in target}}


_ALLOCATION_LIMITS = ("cpus", "memory_mb", "gpus")
SITE_SUBMISSION_FIELDS = ("account", "qos", "constraint", "gres", "extra_args")
SUBMISSION_FIELDS = {"queue", "resources", "queue_wait_seconds", *SITE_SUBMISSION_FIELDS}


def _validate_extra_args(value):
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("submission.extra_args must be an array of at most 32 arguments")
    for item in value:
        if not isinstance(item, str) or not item or len(item) > 256 or any(ch in item for ch in "\n\r\0"):
            raise ValueError("submission.extra_args contains an invalid argument")
        head = item.split("=", 1)[0]
        if head in _RESERVED_LONG_EXTRA_FLAGS or (
            head.startswith("--") and len(head) >= 4
            and any(flag.startswith(head) for flag in _RESERVED_LONG_EXTRA_FLAGS if flag != "--")
        ):
            raise ValueError(f"submission.extra_args cannot override reserved scheduler flag: {head}")
        if any(item == flag or item.startswith(flag) for flag in _RESERVED_SHORT_EXTRA_FLAGS):
            raise ValueError(f"submission.extra_args cannot override reserved scheduler flag: {item[:2]}")


def resolve_submission(config, environment, backend=None, *, requested=None):
    """Merge installation resource defaults; queue allowlists are permissions, not defaults."""
    target = config["targets"][environment]
    binding = target.get("backends", {}).get(backend, {})
    base = target.get("submission", {})
    override = binding.get("submission", {})
    if isinstance(requested, dict) and "extra_args" in requested:
        raise ValueError("submission.extra_args is installation-configured only and cannot be set per-Job")
    result = {"resources": {}}
    for settings in (base, override, {} if requested is None else requested):
        validate_submission(settings, executor=target['executor'])
        result = {**result, **settings, "resources": {**result['resources'], **settings.get('resources', {})}}
    result = validate_submission(result,
                               allowed_queues=(target.get('allowed_queues', []), binding.get('allowed_queues', [])),
                               executor=target['executor'])
    # Native resource strings have no portable GPU count. A capped entry
    # requires a verifiable allocation even when the value came from defaults.
    if 'gres' in result and 'gpus' in target.get('limits', {}):
        raise ValueError('submission_resource_limit_unverifiable: use resources.gpus instead of gres with a GPU limit')
    if 'select' in result['resources'] and not target.get('limits', {}).keys().isdisjoint(_ALLOCATION_LIMITS):
        raise ValueError('submission_resource_limit_unverifiable: use explicit resources with entry allocation limits')
    for key, limit in target.get('limits', {}).items():
        amount = result['resources'].get(key)
        if amount is not None and (walltime_seconds(amount) > walltime_seconds(limit) if key == 'walltime' else amount > limit):
            raise ValueError('submission_resource_limit_exceeded: ' + key)
    return result


def validate_submission(result, *, allowed_queues=(), executor=None):
    """Validate resolved resources; platform adapters never merge defaults."""
    _keys(result, SUBMISSION_FIELDS, "submission")
    if "queue_wait_seconds" in result and (type(result["queue_wait_seconds"]) is not int or result["queue_wait_seconds"] < 1):
        raise ValueError("queue_wait_seconds must be positive")
    queue = result.get("queue")
    if "queue" in result and (not isinstance(queue, str) or not re.fullmatch(QUEUE_PATTERN, queue)):
        raise ValueError("submission.queue is invalid")
    for field, pattern in (
        ("account", SITE_TOKEN_PATTERN),
        ("qos", SITE_TOKEN_PATTERN),
        ("constraint", CONSTRAINT_PATTERN),
        ("gres", GRES_PATTERN),
    ):
        if field in result and (not isinstance(result[field], str) or not re.fullmatch(pattern, result[field])):
            raise ValueError(f"submission.{field} is invalid")
    if "extra_args" in result:
        _validate_extra_args(result["extra_args"])
    for allowed in allowed_queues:
        if queue and allowed and queue not in allowed:
            raise ValueError("submission queue is not allowed")
    resources = result.get("resources", {})
    if not isinstance(resources, dict):
        raise ValueError("submission.resources must be a table")
    if set(resources) - {"cpus", "memory_mb", "gpus", "walltime", "select"}:
        raise ValueError("unsupported submission resource")
    if "select" in resources and (not isinstance(resources['select'], str)
            or not re.fullmatch(r'[A-Za-z0-9_=:+.-]+', resources['select'])):
        raise ValueError("submission.resources.select is invalid")
    if 'select' in resources:
        if {'cpus', 'memory_mb', 'gpus'} & resources.keys():
            raise ValueError('use select or cpus/memory_mb/gpus, not both')
    for field in ("cpus", "memory_mb", "gpus"):
        if field in resources and (type(resources[field]) is not int or resources[field] < 1):
            raise ValueError("submission.resources." + field + " must be positive")
    if "walltime" in resources:
        walltime_seconds(resources["walltime"])
    return result


def walltime_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+:[0-5][0-9]:[0-5][0-9]", value):
        raise ValueError("submission.resources.walltime must be HH:MM:SS")
    hours, minutes, seconds = map(int, value.split(':'))
    total = hours * 3600 + minutes * 60 + seconds
    if not total:
        raise ValueError("submission.resources.walltime must be positive")
    return total


def execution_timeout(timeout, resources):
    """One effective process limit, whether the target is local or remote."""
    if 'walltime' not in resources:
        return timeout
    walltime = walltime_seconds(resources['walltime'])
    return min(timeout, walltime) if timeout is not None else walltime


def job_config_schema(*, binding_names=()):
    """Generate the editor schema, optionally checking named binding overrides."""
    binding_names = sorted(set(binding_names))

    def record(properties, required=()):
        return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}
    def text(pattern=None):
        return {'type': 'string', 'minLength': 1, **({'pattern': pattern} if pattern else {})}
    def integer(maximum=None):
        return {'type': 'integer', 'minimum': 1, **({'maximum': maximum} if maximum else {})}
    absolute = text(r'^/(?!$)(?!.*(?:^|/)\.\.(?:/|$))[^\n\r\u0000]+$')
    queues = {'type': 'array', 'uniqueItems': True, 'items': text('^' + QUEUE_PATTERN + '$')}
    strict_conda_python = record(
        {'manager': {'const': 'conda'}, 'verification': {'const': 'strict'},
         **{key: absolute for key in ('conda_executable', 'prefix', 'lock_ref')}},
        ('manager', 'conda_executable', 'prefix', 'lock_ref'),
    )
    requirements_conda_python = record(
        {'manager': {'const': 'conda'}, 'verification': {'const': 'requirements'},
         **{key: absolute for key in ('conda_executable', 'prefix', 'lock_ref')}},
        ('manager', 'conda_executable', 'prefix', 'verification'),
    )
    custom_python = record(
        {'manager': {'const': 'custom'}, 'verification': {'const': 'requirements'},
         'executable': absolute, 'prefix': absolute},
        ('manager', 'executable', 'verification'),
    )
    python = {'oneOf': [strict_conda_python, requirements_conda_python, custom_python]}
    resources = record({'cpus': integer(), 'memory_mb': integer(), 'gpus': integer(),
                        'walltime': text(r'^(?!0+:00:00$)[0-9]+:[0-5][0-9]:[0-5][0-9]$'), 'select': text(r'^[A-Za-z0-9_=:+.-]+$')})
    resources['not'] = {'anyOf': [{'required': ['select', name]} for name in ('cpus', 'memory_mb', 'gpus')]}
    submission = record({
        'queue': text('^' + QUEUE_PATTERN + '$'),
        'queue_wait_seconds': integer(),
        'account': text('^' + SITE_TOKEN_PATTERN + '$'),
        'qos': text('^' + SITE_TOKEN_PATTERN + '$'),
        'constraint': text('^' + CONSTRAINT_PATTERN + '$'),
        'gres': text('^' + GRES_PATTERN + '$'),
        'extra_args': {'type': 'array', 'maxItems': 32, 'items': text('^' + EXTRA_ARG_PATTERN + '$')},
        'resources': resources,
    })
    backend = record({'command': {'oneOf': [text(), {'type': 'array', 'minItems': 1, 'items': text()}]},
                      'python': python, 'activation_script': absolute, 'scratch_root': absolute,
                      'allowed_queues': queues, 'submission': submission,
                      'environment': {'type': 'object', 'propertyNames': {'pattern': r'^[A-Za-z_][A-Za-z0-9_]*$'},
                                      'additionalProperties': {'type': 'string', 'pattern': r'^[^\u0000]*$'}}})
    storage = record({'work_root': absolute, 'scratch_root': absolute,
                      'file_mode': {'enum': ['staged', 'shared']}})
    bindings = {'type': 'object', 'propertyNames': {'pattern': '^' + NAME_PATTERN + '$'}, 'additionalProperties': backend}
    shared = {'python': python, 'bindings': bindings, 'storage': storage,
              'submission': submission, 'allowed_queues': queues}
    limits = record({'max_in_flight': integer(), 'cpus': integer(), 'memory_mb': integer(),
                     'gpus': integer(), 'walltime': resources['properties']['walltime']})
    entry = record({**shared, 'executor': text('^' + NAME_PATTERN + '$'),
                    'adapter': text(r'^[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9_]*$'),
                    'handler': {'type': 'array', 'minItems': 1, 'items': text()},
                    'handler_environment': backend['properties']['environment'],
                    'cluster_name': text('^' + NAME_PATTERN + '$'), 'limits': limits}, ('executor',))
    entry['anyOf'] = [{'required': ['handler']}, {'required': ['adapter']}]
    platform = record({**shared, 'display_name': text(), 'enabled': {'type': 'boolean'},
        'aliases': {'type': 'array', 'uniqueItems': True, 'items': text('^' + NAME_PATTERN + '$')},
        'transport': {'enum': ['local', 'ssh']},
        'ssh_host': text(r'^[A-Za-z0-9][A-Za-z0-9_.@:-]*$'), 'ssh_config': absolute,
        'default_scheduler': text('^' + NAME_PATTERN + '$'),
        'schedulers': {'type': 'object', 'propertyNames': {'pattern': '^' + NAME_PATTERN + '$'}, 'additionalProperties': entry},
        **{name: integer(limit) for name, limit in TIMEOUT_LIMITS.items()}}, ('transport',))
    platform['allOf'] = [
        {'if': {'properties': {'transport': {'const': 'ssh'}}},
         'then': {'required': ['ssh_host'],
                  'properties': {'schedulers': {'additionalProperties': {'required': ['handler']}}}},
         'else': {'not': {'anyOf': [{'required': [key]} for key in ('ssh_host', 'ssh_config')]}}},
        {'anyOf': [
            {'required': ['storage'], 'properties': {'storage': {'required': ['work_root']}}},
            {'properties': {'schedulers': {'additionalProperties': {
                'required': ['storage'], 'properties': {'storage': {'required': ['work_root']}}}}}},
        ]},
        {'if': {'properties': {'enabled': {'const': False}}, 'required': ['enabled']},
         'else': {'required': ['schedulers', 'default_scheduler'],
                  'properties': {'schedulers': {'minProperties': 1}}}}]
    # Scheduler limits apply to its own defaults, local backend overrides,
    # and defaults inherited by every scheduler on the platform.
    entry['allOf'] = []
    for fields, forbidden in (
        (('gpus',), {'required': ['gres']}),
        (_ALLOCATION_LIMITS, {'required': ['resources'], 'properties': {'resources': {'required': ['select']}}}),
    ):
        capped = {'required': ['limits'], 'properties': {
            'limits': {'anyOf': [{'required': [key]} for key in fields]}}}
        allowed = {'properties': {'submission': {'not': forbidden}}}
        entry['allOf'].append({'if': capped, 'then': {'properties': {
            **allowed['properties'], 'bindings': {'additionalProperties': allowed}}}})
        platform['allOf'].append({
            'if': {'required': ['submission'], 'properties': {'submission': forbidden}},
            'then': {'properties': {'schedulers': {'additionalProperties': {'not': capped}}}},
        })

        # A capped scheduler must replace each incompatible platform binding.
        # Standard JSON Schema cannot compare arbitrary keys across objects.
        # Without concrete names we can still rule out absent or empty overrides.
        incompatible = {'not': {'additionalProperties': allowed}}
        overrides = [(incompatible, {'minProperties': 1})]
        for name in binding_names:
            conflict = {'required': [name], 'properties': {name: {'not': allowed}}}
            overrides.append((conflict, {'required': [name]}))
        for conflict, replacement in overrides:
            scheduler_rule = {'if': capped, 'then': {
                'required': ['bindings'], 'properties': {'bindings': replacement}}}
            platform['allOf'].append({
                'if': {'required': ['bindings'], 'properties': {
                    'enabled': {'const': True}, 'bindings': conflict}},
                'then': {'properties': {'schedulers': {'additionalProperties': scheduler_rule}}},
            })

    execution = record({'schema_version': {'const': 2}, 'default_platform': text('^' + NAME_PATTERN + '$'),
                        'platforms': {'type': 'object', 'minProperties': 1,
                                      'propertyNames': {'pattern': '^' + NAME_PATTERN + '$'},
                                      'additionalProperties': platform}},
                       ('schema_version', 'default_platform', 'platforms'))
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema', 'title': 'Execution platforms',
            **record({'execution': execution}, ('execution',))}
