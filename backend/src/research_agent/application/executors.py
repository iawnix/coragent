"""Prepare installed execution descriptors without running science or writing State.

The manifest owns method-specific argv, inputs, outputs and the pure CLI parser.
The Job configuration owns target commands and interpreters. Only job_start may
turn the resulting reviewed file into a prepared reference and an Attempt.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import re
from pathlib import Path

from research_agent.jobs.config_contract import (
    binding_digest, configured_targets, load_job_config, bound_target, python_command,
    resolve_job_config_path, resolve_python, target_identity,
)
from research_agent.jobs.environment import probe_binding, guarded_command
from research_agent.jobs.inputs import content_digest
from research_agent.application.execution_catalog import installed_catalogs
from research_agent.application.execution_resources import check_item_backend, check_staged_files


class RunnerArgumentsError(ValueError):
    """An expected runner CLI validation failure, safe to display without a traceback."""


def registered_executor(identifier, version):
    from .execution_catalog import registered_entry
    return registered_entry("executors", identifier, version)


def list_recipes(*, executor=None, version=None, backend=None, skill=None, details=False,
                 config=None, target=None):
    """Index preparation shortcuts, independently of scientific capability."""
    settings = load_job_config(config) if config else None
    if config:
        target = preparation_target(settings, target)

    recipes = []
    catalogs = installed_catalogs()
    # Short CLI filters remain valid only when they identify a single Skill.
    if skill and '/' not in skill:
        matches = {entry['skill'] for catalog in catalogs for entry in catalog['executors']
                   if entry.get('skill', '').rsplit('/', 1)[-1] == skill}
        if len(matches) > 1:
            raise ValueError('ambiguous Skill: use ' + ' or '.join(sorted(matches)))
        if matches:
            skill = matches.pop()
    for catalog in catalogs:
        for entry in catalog['executors']:
            if any(value is not None and entry.get(key) != value for key, value in
                   [('id', executor), ('version', version), ('backend', backend), ('skill', skill)]):
                continue
            row = copy.deepcopy(entry) if details else {
                key: entry[key] for key in ('id', 'version', 'skill', 'backend', 'runtime', 'inputs') if key in entry}
            if settings:
                row['binding_status'] = ('configured' if entry['backend'] in
                    configured_targets(settings)[target].get('backends', {}) else 'not_configured')
            recipes.append(row)
    return {'scope': 'predefined_recipes', 'software_availability': 'not_checked',
            **({'target': target_identity(target)} if target else {}), 'recipes': recipes}


def _load_cli(base, descriptor):
    # Catalog verification pins this standard-library-only contract; never
    # import the scientific entrypoint in the control interpreter.
    from research_agent.foundation.plugins import load_verified_module
    relative = descriptor['cli']
    return load_verified_module(base / relative, descriptor['resources'][relative], "research_agent_executor_cli")


def print_runner_help(executor, version):
    base, descriptor = registered_executor(executor, version)
    print(f"Recipe: {executor}@{version}; backend: {descriptor['backend']}")
    print('Managed argv template: ' + json.dumps(descriptor['argv']))
    print('Provide input roles with preparer --input role=file: ' + json.dumps(descriptor['inputs']))
    print('Pass other runner arguments after --. The preparer supplies fixed input/output/executable flags.')
    print('Preparation writes a request, not calculation results. Use --output to obtain request_file and '
          'request_sha256, then submit both with node_id to job_start, regardless of calculation duration.')
    if not descriptor.get('cli'):
        print('No bundled CLI help; consult the method Skill or native program documentation.')
        return
    try:
        _load_cli(base, descriptor).parse_arguments(['--help'])
    except SystemExit as exc:
        if exc.code != 0:
            raise


def _relative(value):
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts or path.as_posix() != value or value == ".":
        raise ValueError("executor_destination_invalid: use a relative Job path")
    if path.parts[0] in {"spec.json", "receipt.json", "status.json", "input_manifest.json", "logs", ".coragent"}:
        raise ValueError("executor_destination_reserved")
    return path


def _validate_forwarded_arguments(template, arguments):
    reserved = {token.split("=", 1)[0] for token in template if token.startswith("-")} | {"--help", "-h"}
    if any(arg.startswith("-") and any(flag.startswith(arg.split("=", 1)[0]) for flag in reserved) for arg in arguments):
        raise ValueError("executor_argument_reserved: fixed arguments are owned by the execution descriptor")


def validate_prepared_entry(params, descriptor, base):
    """An environment observation cannot authorize a different method or binary."""
    metadata = params['metadata']
    selected = metadata['execution_binding']
    argv = metadata['execution_argv']
    command = selected['binding'].get('command', [])
    command = [command] if isinstance(command, str) else command
    replacements = {'{entry}': [descriptor.get('entry', '')], '{command}': command, '{executable}': command,
                    **{f'{{input:{role}}}': [path] for role, path in descriptor['inputs'].items()}}
    template = descriptor['argv']
    index = template.index('{args}') if '{args}' in template else len(template)
    def expand(tokens):
        return [part for token in tokens for part in replacements.get(token, [token])]
    before, after = expand(template[:index]), expand(template[index + 1:])
    end = len(argv) - len(after)
    if (len(argv) < len(before) + len(after) or argv[:len(before)] != before or argv[end:] != after
            or index == len(template) and len(argv) != len(before)):
        raise ValueError('executor_command_mismatch')
    _validate_forwarded_arguments(template, argv[len(before):end])
    resources = descriptor['resources']
    if metadata.get('resources_sha256') != resources:
        raise ValueError('executor_resources_mismatch')
    inputs = {row['destination']: row for row in params.get('inputs', []) if isinstance(row, dict)}
    for path, digest in resources.items():
        if inputs.get(path, {}).get('sha256') != digest.removeprefix('sha256:'):
            raise ValueError('executor_resource_input_missing')
    if any(path not in inputs for path in descriptor['inputs'].values()):
        raise ValueError('executor_role_input_missing')
    expected_roles = {role: {'destination': path, 'sha256': 'sha256:' + inputs[path]['sha256']}
                      for role, path in descriptor['inputs'].items()}
    if metadata.get('input_roles') != expected_roles:
        raise ValueError('executor_input_roles_mismatch')
    if any(output not in params.get('outputs', []) for output in descriptor['outputs']):
        raise ValueError('executor_output_contract_changed')
    from .execution_resources import check_program
    role_sources = {role: inputs[path]['source'] for role, path in descriptor['inputs'].items()}
    for path in descriptor['inputs'].values():
        if content_digest(Path(inputs[path]['source'])) != inputs[path]['sha256']:
            raise ValueError('prepared_input_changed: re-prepare the request')
    arguments = argv[len(before):end]
    normalized, report = check_program(base, descriptor, arguments, role_sources, selected['submission']['resources'])
    check_staged_files(report, params['inputs'])
    if normalized != arguments or metadata.get('program_resources') != report:
        raise ValueError('execution_program_resources_mismatch: prepare again')


def prepare(config, target, executor, version, inputs, arguments=(), *, dependencies=(), collect=(), work_id=None, input_artifact_ids=(), submission=None):
    base, descriptor = registered_executor(executor, version)
    return _prepare(config, target, base, descriptor, descriptor["resources"], inputs, arguments,
                    dependencies=dependencies, collect=collect, work_id=work_id, input_artifact_ids=input_artifact_ids, submission=submission)


def prepare_script(config, target, backend, script, arguments=(), *, dependencies=(), collect=(), work_id=None, input_artifact_ids=(), submission=None):
    """Pin a task-specific Python script without inventing an installed method."""
    script = Path(script).expanduser().resolve()
    if not script.is_file() or script.suffix != ".py":
        raise ValueError("execution_script_invalid: provide an existing Python script")
    descriptor = {"backend": backend, "runtime": "python", "entry": script.name,
                  "argv": ["{entry}", "{args}"], "inputs": {}, "outputs": []}
    return _prepare(config, target, script.parent, descriptor, {script.name: "sha256:" + content_digest(script)},
                    {}, arguments, dependencies=dependencies, collect=collect, work_id=work_id, input_artifact_ids=input_artifact_ids, submission=submission)


def _task_execution():
    value = os.environ.get("CORAGENT_TASK_EXECUTION")
    return json.loads(value) if value else None


def preparation_target(settings, requested=None):
    return bound_target(settings, requested, _task_execution())


def list_python_bindings(settings, requested=None, backend=None):
    """Discover configured interpreters without probing, activating or changing targets."""
    context = _task_execution()
    name = bound_target(settings, requested, context)
    target = configured_targets(settings)[name]
    item = (context or {}).get("item") or {}
    if backend is not None:
        if not backend:
            raise ValueError("python_binding_missing: --backend requires a name")
        check_item_backend(item, backend)
    selected = backend or item.get("backend")
    names = sorted(key for key, binding in target["backends"].items()
                   if (not selected or key == selected) and ("python" in binding or "python" in target))
    if selected and not names:
        raise ValueError("python_binding_missing: selected backend has no Python on the bound target")
    result = {"target": target_identity(name), "transport": target["transport"],
              "software_availability": "not_checked", "python_backends": names}
    # A scheduler may use the same host or a shared filesystem. The interpreter
    # is only a candidate for local helpers, never a replacement for a Job.
    if backend and target["transport"] == "local":
        result["local_helper_argv"] = python_command(resolve_python(settings, name, backend))
    return result


def _prepare(config, target, base, descriptor, resources, inputs, arguments, *, dependencies, collect, work_id, input_artifact_ids, submission):
    settings = load_job_config(config)
    context = _task_execution()
    target = bound_target(settings, target, context)
    if context and context.get("item"):
        item = context["item"]
        check_item_backend(item, descriptor["backend"])
        if work_id is not None and work_id != item["work_id"]:
            raise ValueError("execution_work_id_mismatch")
        work_id = item["work_id"]
        input_artifact_ids = list(dict.fromkeys([*input_artifact_ids, *item["input_artifact_ids"]]))
        requested = (submission or {}).get("resources", {})
        if any(key in requested and requested[key] != value for key, value in item["resources"].items()):
            raise ValueError("execution_item_resources_mismatch")
        submission = {**(submission or {}), "resources": {**requested, **item["resources"]}}

    if not isinstance(inputs, dict) or set(inputs) != set(descriptor["inputs"]):
        raise ValueError("executor_inputs_invalid: provide exactly the declared input roles")
    if not isinstance(arguments, (list, tuple)) or any(not isinstance(arg, str) or "\0" in arg for arg in arguments):
        raise ValueError("executor_arguments_invalid: arguments must be argv strings")
    if (not isinstance(input_artifact_ids, (list, tuple)) or any(not isinstance(ref, str) or not ref for ref in input_artifact_ids)
            or len(set(input_artifact_ids)) != len(input_artifact_ids)):
        raise ValueError("executor_input_artifacts_invalid")
    from .execution_resources import contract, resolve, check_program
    resolved_inputs = {}
    extra_input_artifacts = []
    workspace_root = Path(context["workspace_root"]) if (context and context.get("workspace_root")) else None
    for role, source in inputs.items():
        if isinstance(source, str) and re.fullmatch(r"art_[1-9][0-9]*", source) and workspace_root is not None:
            from research_agent.artifacts.registry import read_manifest

            read_manifest(workspace_root, source)
            resolved_inputs[role] = (workspace_root / "artifacts" / source / "payload").resolve()
            extra_input_artifacts.append(source)
        else:
            resolved_inputs[role] = Path(source).expanduser().resolve()
    inputs = resolved_inputs
    if extra_input_artifacts:
        input_artifact_ids = list(dict.fromkeys([*input_artifact_ids, *extra_input_artifacts]))
    module = contract(base, descriptor)
    requirements = module.requirements(descriptor, list(arguments), inputs) if module else {}
    selected, resource_metadata = resolve(settings, target, descriptor['backend'], descriptor['runtime'],
                                          submission=submission, requirements=requirements,
                                          defaults=module.defaults(descriptor) if module else {})
    arguments, program_resources = check_program(base, descriptor, arguments, inputs, selected['submission']['resources'])
    binding, python, submission = selected["binding"], selected["python"], selected["submission"]
    command = binding.get("command", [])
    command = [command] if isinstance(command, str) else command
    template = descriptor["argv"]
    if arguments and "{args}" not in template:
        raise ValueError("executor_arguments_invalid: this entry has no forwarded arguments")
    uses_command = "{command}" in template or "{executable}" in template
    if uses_command and not command:
        raise ValueError("executor_command_missing")
    if "{executable}" in template and len(command) != 1:
        raise ValueError("executor_command_invalid: this wrapper requires one executable")
    is_custom_script = not descriptor.get("id")
    if not uses_command and command and not is_custom_script:
        raise ValueError("executor_binding_unused_command: the selected Python binding is the sole interpreter")
    staged = []
    destinations = set()

    def stage(source, destination, expected=None):
        destination_path = _relative(destination)
        if any(destination_path == item or destination_path in item.parents or item in destination_path.parents for item in destinations):
            raise ValueError("executor_input_destinations_overlap")
        source = Path(source).expanduser().resolve()
        if not source.exists():
            hint = (
                " (collect outputs with job_collect and pass the resulting artifact_id or artifact location "
                "instead of transient runs/jobs paths)"
                if "/runs/jobs/" in source.as_posix()
                else ""
            )
            raise ValueError("executor_input_missing: " + str(source) + hint)
        digest = content_digest(source)
        if expected is not None and expected != "sha256:" + digest:
            raise ValueError("executor_resource_changed: installed resource differs from the verified catalog")
        destinations.add(destination_path)
        staged.append({"source": str(source), "destination": destination, "sha256": digest})

    for path, expected in sorted(resources.items()):
        source = (base / path).resolve()
        if not source.is_relative_to(base) or not source.is_file():
            raise ValueError("executor_resource_invalid")
        stage(source, path, expected)
    for role, destination in descriptor["inputs"].items():
        stage(inputs[role], destination)
    for dependency in dependencies:
        source, separator, destination = dependency.partition("=")
        if not separator:
            raise ValueError("executor_dependency_invalid: use source=destination")
        stage(source, destination)
    if context and context.get("item"):
        from research_agent.artifacts.registry import read_manifest
        workspace = Path(context["workspace_root"])
        for ref in context["item"]["input_artifact_ids"]:
            manifest = read_manifest(workspace, ref)
            stage(workspace / "artifacts" / ref / "payload", "inputs/artifacts/" + ref + "/payload", manifest["sha256"])
    check_staged_files(program_resources, staged)
    outputs = copy.deepcopy(descriptor["outputs"])
    for path in collect:
        _relative(path)
        if any(row["path"] == path for row in outputs):
            raise ValueError("executor_output_duplicate")
        outputs.append({"path": path, "required": True, "min_bytes": 1})
    # Fixed flags are part of the descriptor. Arguments cannot replace its
    # input, output or executable after those were reviewed and pinned.
    _validate_forwarded_arguments(template, arguments)
    argv = []
    substitutions = {"{args}": list(arguments), "{command}": command, "{executable}": command,
                     "{entry}": [descriptor.get("entry", "")],
                     **{f"{{input:{role}}}": [path] for role, path in descriptor["inputs"].items()}}
    for token in template:
        argv.extend(substitutions.get(token, [token]))
    if descriptor.get("cli"):
        cli = _load_cli(base, descriptor)
        diagnostic = io.StringIO()
        try:
            with contextlib.redirect_stderr(diagnostic):
                cli.parse_arguments(argv[1:] if descriptor["runtime"] == "python" else argv[len(command):])
        except SystemExit as exc:
            raise RunnerArgumentsError("runner_arguments_invalid: " + diagnostic.getvalue().strip()) from exc
    execution_argv = list(argv)
    environment_evidence = probe_binding(settings, selected, descriptor.get("requirements", {}))
    module_paths = descriptor.get('module_paths')
    argv, guard_inputs = guarded_command(selected, execution_argv, environment_evidence, module_paths=module_paths)
    staged.extend(guard_inputs)
    identity = binding_digest({"executor": descriptor, "configuration": resource_metadata['configuration_sha256'],
        "submission": submission, "environment": environment_evidence,
        "resources": resources, "arguments": arguments, "outputs": outputs, "input_artifact_ids": input_artifact_ids,
        "inputs": {row["destination"]: row["sha256"] for row in staged}})[7:]
    work_id = work_id or "work_" + identity[:48]
    if not isinstance(work_id, str) or not work_id:
        raise ValueError("work_id_invalid")
    environment = dict(binding.get("environment", {}))
    return {"request_id": "executor_" + hashlib.sha256(work_id.encode()).hexdigest()[:48],
            "work_id": work_id, "command": argv, "execution_target": target_identity(target),
            "inputs": staged, "outputs": outputs, "environment": environment,
            **({"input_artifact_ids": list(input_artifact_ids)} if input_artifact_ids else {}),
            "metadata": {**submission,
                         **({"executor": {"id": descriptor["id"], "version": descriptor["version"]}, **({"skill": descriptor["skill"]} if "skill" in descriptor else {})}
                            if descriptor.get("id") else {"script": {"entry": descriptor["entry"], "sha256": resources[descriptor["entry"]]}}),
                         "resources_sha256": resources, **resource_metadata, 'program_resources': program_resources,
                         "execution_binding": selected, "execution_environment": environment_evidence, "execution_argv": execution_argv,
                         **({'module_paths': module_paths} if module_paths is not None else {}),
                         'input_roles': {role: {'destination': destination,
                             'sha256': 'sha256:' + next(row['sha256'] for row in staged if row['destination'] == destination)}
                             for role, destination in descriptor['inputs'].items()},
                         **({"python_binding": python} if python else {})}}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, add_help=False)
    parser.add_argument("-h", "--help", action="store_true", help="Show preparer help, or the selected executor's runner help")
    parser.add_argument("--list", action="store_true", help="List predefined recipes; this is not a software availability check")
    parser.add_argument("--list-python", action="store_true",
                        help="List Python backends on the bound target. Add --backend NAME for local helper argv when available.")
    parser.add_argument("--details", action="store_true", help="Include full descriptors with --list")
    parser.add_argument("--skill", help="Filter --list by Skill name (plugin/skill for plugin Skills)")
    parser.add_argument("--config")
    parser.add_argument("--platform", help="Named execution platform")
    parser.add_argument("--scheduler-entry", help="Scheduler entry within the selected platform")
    parser.add_argument("--executor")
    parser.add_argument("--version")
    parser.add_argument("--script", help="Pin a task-specific Python script and run it in the --backend Python binding; requires --backend, not executor/version/input")
    parser.add_argument("--backend", help="Named Python backend for --script (for example a configured scientific Python binding), or backend filter for --list")
    parser.add_argument("--input", action="append", default=[], help="role=source path")
    parser.add_argument("--input-artifact", action="append", default=[], help="Registered input Artifact id or reference, whose bytes must be staged")
    parser.add_argument("--dependency", action="append", default=[], help="source=relative Job destination")
    parser.add_argument("--collect", action="append", default=[], help="Required relative Job output the script actually writes; does not create a file or redirect stdout (captured in logs/stdout.log)")
    parser.add_argument("--work-id", help="New identity for an intentional recalculation")
    parser.add_argument("--cpus", type=int, help="Total CPUs for this Job; configured values are defaults, not limits")
    parser.add_argument("--job-memory-mb", type=int, help="Total Job memory in MiB, including program overhead")
    parser.add_argument("--gpus", type=int, help="GPUs for this Job on an external scheduler")
    parser.add_argument("--walltime", help="Job time limit HH:MM:SS")
    parser.add_argument("--queue", help="Scheduler queue, subject to configured permissions")
    parser.add_argument("--queue-wait-seconds", type=int, help="Maximum scheduler queue wait")
    parser.add_argument("--account", help="Scheduler billing account / project")
    parser.add_argument("--qos", help="Scheduler quality-of-service (QoS) name")
    parser.add_argument("--constraint", help="Scheduler node constraint expression")
    parser.add_argument("--gres", help="Generic resource specification supported by the target scheduler")
    parser.add_argument("--output", help="Save a Job request (not calculation results); relative paths resolve from the command cwd. Print request_file and request_sha256 for job_start")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.scheduler_entry and not args.platform:
        parser.error("--scheduler-entry requires --platform")
    selection = ({"platform": args.platform, **({"scheduler_entry": args.scheduler_entry} if args.scheduler_entry else {})} if args.platform else None)
    if args.help:
        if args.executor:
            if not args.version:
                parser.error("selected runner help requires --executor and --version")
            print_runner_help(args.executor, args.version)
        else:
            parser.print_help()
        return
    if args.list_python:
        if any(value != parser.get_default(key) for key, value in vars(args).items()
               if key not in {"list_python", "config", "platform", "scheduler_entry", "backend", "arguments"}) or args.arguments:
            parser.error("--list-python accepts only --config, --platform, --scheduler-entry and --backend")
        try:
            settings = load_job_config(resolve_job_config_path(args.config))
            print(json.dumps(list_python_bindings(settings, selection, args.backend)))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return
    if args.list:
        try:
            resolved_config = resolve_job_config_path(args.config, required=bool(args.config)) if args.config is not None else None
            recipes = list_recipes(executor=args.executor, version=args.version, backend=args.backend,
                skill=args.skill, details=args.details, config=resolved_config, target=selection)
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(recipes, indent=2))
        return
    if args.details or args.skill:
        parser.error("--details and --skill require --list")
    try:
        config_path = resolve_job_config_path(args.config, required=True)
    except ValueError as exc:
        parser.error(str(exc))
    if args.script:
        if not args.backend or args.executor or args.version or args.input:
            parser.error("--script requires --backend; do not combine it with executor/version/input")
    elif not args.executor or not args.version or args.backend:
        parser.error("--executor and --version are required; --backend is only for task-specific scripts")
    inputs = {}
    for item in args.input:
        role, separator, source = item.partition("=")
        if not separator or role in inputs or not source:
            parser.error("--input must be a unique role=source path")
        inputs[role] = source
    arguments = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
    options = {"dependencies": args.dependency, "collect": args.collect, "work_id": args.work_id, "input_artifact_ids": args.input_artifact}
    options['submission'] = {'resources': {key: value for key, value in {
        'cpus': args.cpus, 'memory_mb': args.job_memory_mb, 'gpus': args.gpus, 'walltime': args.walltime}.items() if value is not None},
        **{key: value for key, value in {
            'queue': args.queue, 'queue_wait_seconds': args.queue_wait_seconds,
            'account': args.account, 'qos': args.qos, 'constraint': args.constraint, 'gres': args.gres,
        }.items() if value is not None}}
    try:
        target = preparation_target(load_job_config(config_path), selection)
        request = (prepare_script(config_path, target_identity(target), args.backend, args.script, arguments, **options)
                   if args.script else prepare(config_path, target_identity(target), args.executor, args.version, inputs, arguments, **options))
    except (RunnerArgumentsError, ValueError) as exc:
        parser.exit(2, str(exc) + '\n')
    encoded = (json.dumps(request, indent=2) + "\n").encode()
    if args.output:
        path = Path(args.output).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encoded)
        print(json.dumps({
            "request_file": str(path),
            "request_sha256": hashlib.sha256(encoded).hexdigest(),
            "summary": _request_summary(request),
        }))
    else:
        print(encoded.decode(), end="")


def _request_summary(request):
    """Return a compact, secret-free summary of a prepared Job request for CLI stdout."""
    meta = request.get("metadata") or {}
    binding = meta.get("execution_binding") or {}
    resource_keys = set((meta.get("resources_sha256") or {}).keys())
    summary = {
        "work_id": request.get("work_id"),
        "execution_target": request.get("execution_target"),
        "backend": binding.get("backend"),
        "runtime": binding.get("runtime"),
    }
    if isinstance(meta.get("executor"), dict):
        summary["executor"] = f"{meta['executor'].get('id')}@{meta['executor'].get('version')}"
    elif isinstance(meta.get("script"), dict):
        summary["script"] = meta["script"].get("entry")
    summary["execution_argv"] = meta.get("execution_argv") or []
    summary["inputs"] = [
        row["destination"]
        for row in (request.get("inputs") or [])
        if isinstance(row, dict)
        and row.get("destination")
        and not str(row["destination"]).startswith(".coragent/")
        and row["destination"] not in resource_keys
    ]
    if resource_keys:
        summary["resource_file_count"] = len(resource_keys)
    if meta.get("input_roles"):
        summary["input_roles"] = {role: info.get("destination") for role, info in meta["input_roles"].items() if isinstance(info, dict)}
    if request.get("input_artifact_ids"):
        summary["input_artifact_ids"] = list(request["input_artifact_ids"])
    summary["outputs"] = [
        row["path"]
        for row in (request.get("outputs") or [])
        if isinstance(row, dict) and row.get("path")
    ]
    for field in ("resources", "queue", "account", "qos", "constraint", "gres", "program_resources"):
        if meta.get(field):
            summary[field] = meta[field]
    return summary


if __name__ == "__main__":
    main()
