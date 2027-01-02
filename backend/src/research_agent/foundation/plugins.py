"""Discovery and integrity verification for optional CoRAgent Plugins.

Core CoRAgent runs with zero Plugins installed. Optional packs are
self-contained directories declaring ``plugin.json``
using Agent Plugins 1.0 and a SHA-256 resource manifest
(``resources.json``). Both Python and Node apply the same discovery order and
integrity rules.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
import types
import subprocess
import signal
import base64
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from research_agent.foundation.path_safety import path_has_symlink, resolve_package_root
from research_agent.foundation.plugin_manifest import SCHEMA as PLUGIN_SCHEMA, normalize_manifest

RESOURCES_SCHEMA = "coragent-resources/1"
PLUGIN_DIRS_ENV = "CORAGENT_PLUGIN_DIRS"
INSTALL_ROOT_ENV = "CORAGENT_INSTALL_ROOT"
PLUGIN_ID_PATTERN = re.compile(r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?$")
SECTION_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
ENV_VAR_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
_FORBIDDEN_PASS_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "PLUGIN_ROOT", "PLUGIN_DATA", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AZURE_OPENAI_API_KEY",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
})


def _is_restricted_pass_env(name: str) -> bool:
    return (
        name in _FORBIDDEN_PASS_ENV
        or name.startswith(("CORAGENT_", "PI_", "LD_", "DYLD_", "PYTHON", "NODE_"))
        or name.endswith(("_SECRET", "_TOKEN", "_PASSWORD", "_API_KEY", "_PRIVATE_KEY", "_CREDENTIAL"))
    )


def expand_plugin_command(
    command: list[str],
    plugin_root: Path | str,
    *,
    python_executable: str | None = None,
    node_executable: str | None = None,
) -> list[str]:
    """Expand verified `{python}`, `{node}`, and `{plugin}/...` tokens identically across runners."""
    root = Path(plugin_root)
    python_bin = python_executable or sys.executable
    expanded: list[str] = []
    for arg in command:
        if arg == "{python}":
            expanded.append(python_bin)
        elif arg == "{node}":
            node_bin = node_executable or os.environ.get("CORAGENT_NODE") or shutil.which("node")
            if not node_bin:
                raise ValueError("Node runtime is required to execute a {node} plugin command")
            expanded.append(node_bin)
        elif arg.startswith("{plugin}/"):
            expanded.append(str(root / arg[9:]))
        else:
            expanded.append(arg)
    return expanded


def resolve_plugin_env_additions(
    plugin: dict[str, Any],
    declaration: dict[str, Any],
    plugin_id: str,
    *,
    config_dir: str | Path | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve declared `pass_environment` and `config_environment` variables consistently."""
    from research_agent.foundation.plugin_snapshot import _CONFIG_ENV_VAR_PATTERN, _is_restricted_config_env

    source_env = os.environ if environ is None else environ
    additions: dict[str, str] = {}
    for name in declaration.get("pass_environment", []):
        if _is_restricted_pass_env(name):
            raise ValueError(f"Plugin command cannot request restricted environment variable: {name}")
        if name in source_env:
            additions[name] = source_env[name]
    override_key = f"CORAGENT_PLUGIN_{re.sub(r'[^A-Za-z0-9]+', '_', plugin_id).upper()}_CONFIG"
    override = source_env.get(override_key, "").strip()
    config_root = Path(config_dir) if config_dir else None
    if override and declaration.get("config_environment"):
        additions[override_key] = override
    for reference in declaration.get("config_environment", []):
        section, field = reference.split(".")
        section_info = plugin.get("config_sections", {}).get(section)
        if not section_info:
            continue
        candidates: list[Path] = []
        if override:
            candidates.append(Path(override))
        elif config_root:
            candidates.append(config_root / section_info["generated_filename"])
        for path in candidates:
            if not path.exists() and not path.is_symlink():
                continue
            if path_has_symlink(path) or not path.is_file() or path.stat().st_mode & 0o077:
                raise ValueError("plugin configuration must be a private regular file")
            variable = tomllib.loads(path.read_text(encoding="utf-8")).get(field)
            if variable is not None:
                if (
                    not isinstance(variable, str)
                    or not _CONFIG_ENV_VAR_PATTERN.fullmatch(variable)
                    or _is_restricted_config_env(variable)
                ):
                    raise ValueError("invalid configured credential environment variable")
                if variable in source_env:
                    additions[variable] = source_env[variable]
            break
    return additions


def validate_plugin_tools(value, root, *, name_pattern=_TOOL_NAME_PATTERN):
    """Small process-tool ABI shared with the Node loader; no executable imports."""
    if not isinstance(value, list):
        raise ValueError("plugin tools must be an array")
    seen = set()
    for tool in value:
        if not isinstance(tool, dict) or set(tool) - {
            'name', 'description', 'parameters', 'command', 'effect', 'timeout_seconds', 'pass_environment', 'config_environment',
        }:
            raise ValueError("invalid plugin tool declaration")
        name = tool.get('name')
        if not isinstance(name, str) or not name_pattern.fullmatch(name) or name in seen:
            raise ValueError("invalid or duplicate plugin tool name")
        seen.add(name)
        if not isinstance(tool.get('description'), str) or not tool['description'].strip():
            raise ValueError("plugin tool description is required")
        if not isinstance(tool.get('parameters'), dict) or tool['parameters'].get('type') != 'object':
            raise ValueError("plugin tool parameters must be an object schema")
        if tool.get('effect') not in ('read', 'external_write'):
            raise ValueError("plugin tool effect must be read or external_write")
        timeout = tool.get('timeout_seconds', 60)
        if type(timeout) is not int or not 1 <= timeout <= 2_147_483:
            raise ValueError("plugin tool timeout must be between 1 and 2147483 seconds")
        names = _string_list(tool, 'pass_environment')
        if any(not ENV_VAR_PATTERN.fullmatch(name) or _is_restricted_pass_env(name) for name in names):
            raise ValueError('invalid plugin tool environment variable')
        bindings = _string_list(tool, 'config_environment')
        if any(not re.fullmatch(r'[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*', v) for v in bindings):
            raise ValueError('invalid plugin tool configuration environment')
        command = tool.get('command')
        if not isinstance(command, list) or not command or any(not isinstance(arg, str) or not arg or '\0' in arg for arg in command):
            raise ValueError("plugin tool command must be a non-empty argv")
        head = command[0]
        head_name = PurePosixPath(head).name
        if not (head in {'{python}', '{node}'} or head.startswith('{plugin}/')
                or re.fullmatch(r'(?:python(?:\d+(?:\.\d+)?)?|node(?:-\d+)?|nodejs)', head_name)):
            raise ValueError("plugin tool command[0] must be a verified plugin entrypoint or Python/Node runtime")
        if any(arg in {'-c', '-e', '--eval', '-p', '--print'} for arg in command[1:]):
            raise ValueError("plugin tool command cannot use inline code evaluation flags")
        resources = [arg.removeprefix('{plugin}/') for arg in command if arg.startswith('{plugin}/')]
        if not resources:
            raise ValueError("plugin tool command must reference its own verified entrypoint")
        for relative in resources:
            if not _owned_relative(root, relative).is_file():
                raise ValueError("plugin tool entrypoint is missing")
    return value


def _owned_relative(root: Path, value: str, *, allow_dot: bool = False) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError(f"plugin path is invalid: {value!r}")
    rel = PurePosixPath(value)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"plugin path escapes pack root: {value}")
    if value == ".":
        if not allow_dot:
            raise ValueError("plugin file path cannot be '.'")
        return root
    if rel.as_posix() != value:
        raise ValueError(f"plugin path must be normalized POSIX relative: {value}")
    target = root / rel
    current = target
    while current != root:
        if current.is_symlink():
            raise ValueError(f"plugin resource cannot be a symlink: {value}")
        current = current.parent
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"plugin path escapes pack root: {value}")
    return target


def _string_list(manifest: dict[str, Any], field: str) -> list[str]:
    raw = manifest.get(field, [])
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise ValueError(f"plugin field {field!r} must be a list of non-empty strings")
    if len(set(raw)) != len(raw):
        raise ValueError(f"plugin field {field!r} contains duplicate entries")
    return list(raw)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _walk_regular_files(root: Path) -> list[Path]:
    files: list[Path] = []
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"plugin root must be a physical directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            if child.is_symlink():
                raise ValueError(f"plugin cannot contain symlink directory: {child.relative_to(root).as_posix()}")
            if name == "__pycache__":
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            child = current / name
            if child.is_symlink():
                raise ValueError(f"plugin cannot contain symlink file: {child.relative_to(root).as_posix()}")
            if name.endswith((".pyc", ".pyo")):
                continue
            if not child.is_file():
                raise ValueError(f"plugin entry is not a regular file: {child.relative_to(root).as_posix()}")
            files.append(child)
    return files


def verify_plugin(pack_root: str | Path, *, verify_resources: bool = True) -> dict[str, Any]:
    """Validate one Plugin directory and verify its SHA-256 resource manifest."""
    raw = Path(pack_root).expanduser()
    if path_has_symlink(raw):
        raise ValueError(f"plugin path cannot contain symlinks: {raw}")
    root = raw.resolve()
    if not root.is_dir():
        raise ValueError(f"plugin directory does not exist: {root}")
    manifest_path = root / "plugin.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError(f"plugin is missing plugin.json: {root}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid plugin manifest: {manifest_path}") from exc
    manifest = normalize_manifest(manifest)
    plugin_id = manifest.get("id")
    if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        raise ValueError(f"invalid plugin id: {plugin_id!r}")
    name = manifest.get("name")
    version = manifest.get("version")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"plugin {plugin_id} requires a non-empty name")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"plugin {plugin_id} requires a non-empty version")

    tools = validate_plugin_tools(manifest.get("tools", []), root)
    skills = _string_list(manifest, "skills") if 'skills' in manifest else (['skills'] if (root / 'skills').is_dir() else [])
    execution = _string_list(manifest, "execution")
    environments = _string_list(manifest, "environments")
    material_extensions = _string_list(manifest, "material_extensions")
    if len(material_extensions) > 64 or any(not re.fullmatch(r"\.[a-z0-9]{1,16}", ext) for ext in material_extensions):
        raise ValueError(f"plugin {plugin_id} has invalid material_extensions")
    skill_paths = []
    for item in skills:
        target = _owned_relative(root, item, allow_dot=True)
        if not target.is_dir():
            raise ValueError(f"plugin {plugin_id} skill directory is missing: {item}")
        skill_paths.append(target)
    execution_paths = []
    for item in execution:
        target = _owned_relative(root, item)
        if not target.is_file():
            raise ValueError(f"plugin {plugin_id} execution catalog is missing: {item}")
        execution_paths.append(target)
    environment_paths = []
    for item in environments:
        target = _owned_relative(root, item)
        if not target.is_file():
            raise ValueError(f"plugin {plugin_id} environment manifest is missing: {item}")
        environment_paths.append(target)

    raw_sections = manifest.get("config_sections", {})
    if not isinstance(raw_sections, dict):
        raise ValueError(f"plugin {plugin_id} config_sections must be an object")
    config_sections: dict[str, dict[str, Any]] = {}
    filenames: set[str] = set()
    for sec_name, spec in raw_sections.items():
        if not isinstance(sec_name, str) or not SECTION_NAME_PATTERN.fullmatch(sec_name):
            raise ValueError(f"plugin {plugin_id} has invalid config section name: {sec_name!r}")
        if not isinstance(spec, dict) or set(spec) - {'validator', 'validator_function', 'generated_filename', 'env_var', 'inject_backends'}:
            raise ValueError(f"plugin {plugin_id} config_sections.{sec_name} must be an object")
        validator_rel = spec.get("validator")
        validator_fn = spec.get("validator_function")
        if not isinstance(validator_rel, str) or not validator_rel:
            raise ValueError(f"plugin {plugin_id} config_sections.{sec_name}.validator is required")
        if not isinstance(validator_fn, str) or not IDENTIFIER_PATTERN.fullmatch(validator_fn):
            raise ValueError(f"plugin {plugin_id} config_sections.{sec_name}.validator_function is invalid")
        validator_path = _owned_relative(root, validator_rel)
        if not validator_path.is_file():
            raise ValueError(f"plugin {plugin_id} config_sections.{sec_name}.validator is missing: {validator_rel}")
        env_var = spec.get("env_var")
        if env_var is not None and (not isinstance(env_var, str) or not ENV_VAR_PATTERN.fullmatch(env_var)):
            raise ValueError(f"plugin {plugin_id} config_sections.{sec_name}.env_var is invalid: {env_var!r}")
        inject_backends = _string_list(spec, "inject_backends")
        generated_filename = spec.get("generated_filename", f"{sec_name}.toml")
        if not isinstance(generated_filename, str) or "/" in generated_filename or "\\" in generated_filename or generated_filename in {"", ".", ".."}:
            raise ValueError(f"plugin {plugin_id} config_sections.{sec_name}.generated_filename is invalid")
        if generated_filename in filenames:
            raise ValueError("duplicate plugin configuration filename")
        filenames.add(generated_filename)
        config_sections[sec_name] = {
            "plugin_id": plugin_id,
            "section": sec_name,
            "validator": validator_rel,
            "validator_path": validator_path,
            "validator_function": validator_fn,
            "env_var": env_var,
            "inject_backends": inject_backends,
            "generated_filename": generated_filename,
        }

    for tool in tools:
        if any(ref.split('.')[0] not in config_sections for ref in tool.get('config_environment', [])):
            raise ValueError('tool references an undeclared configuration section')

    resources_rel = manifest.get("resources", "resources.json")
    if not isinstance(resources_rel, str) or not resources_rel:
        raise ValueError(f"plugin {plugin_id} resources manifest path is invalid")
    resources_path = _owned_relative(root, resources_rel)
    resources_files: dict[str, str] = {}
    if verify_resources:
        if not resources_path.is_file():
            raise ValueError(f"plugin {plugin_id} is missing resource inventory: {resources_rel}")
        try:
            inventory = json.loads(resources_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid plugin resource inventory: {resources_path}") from exc
        if not isinstance(inventory, dict) or inventory.get("schema_version") != RESOURCES_SCHEMA or not isinstance(inventory.get("files"), dict):
            raise ValueError(f"unsupported plugin resource inventory schema: {resources_path}")
        resources_files = dict(inventory["files"])
        observed: set[str] = set()
        for file_path in _walk_regular_files(root):
            key = file_path.relative_to(root).as_posix()
            if key == resources_rel:
                continue
            observed.add(key)
            digest = "sha256:" + hashlib.sha256(file_path.read_bytes()).hexdigest()
            if resources_files.get(key) != digest:
                raise ValueError(f"plugin {plugin_id} resource digest mismatch: {key}")
        missing = sorted(set(resources_files) - observed)
        if missing:
            raise ValueError(f"plugin {plugin_id} resource is missing: {missing[0]}")
        for section in config_sections.values():
            section["validator_sha256"] = resources_files[section["validator"]]

    declarations = {}
    for kind in ('commands', 'providers', 'adapters'):
        entries = manifest.get(kind, {})
        if not isinstance(entries, dict):
            raise ValueError('invalid plugin ' + kind)
        allowed_keys = (
            {'command', 'description'}
            if kind == 'adapters'
            else {'command', 'timeout_seconds', 'description', 'pass_environment', 'config_environment'}
        )
        for identifier, entry in entries.items():
            if not SECTION_NAME_PATTERN.fullmatch(identifier) or not isinstance(entry, dict) or set(entry) - allowed_keys:
                raise ValueError('invalid plugin ' + kind + ' entry')
            validate_plugin_tools([{'name': identifier, 'description': entry.get('description', identifier),
                'parameters': {'type': 'object'}, 'effect': 'external_write', **entry}], root, name_pattern=SECTION_NAME_PATTERN)
            if any(ref.split('.')[0] not in config_sections for ref in entry.get('config_environment', [])):
                raise ValueError(f'{kind} entry references an undeclared configuration section')
        declarations[kind] = entries
    durable = _string_list(manifest, 'durable')
    for entry in durable:
        if not _owned_relative(root, entry).is_file():
            raise ValueError('missing Durable extension')
    requires = manifest.get('requires', {})
    if not isinstance(requires, dict) or any(not PLUGIN_ID_PATTERN.fullmatch(k) or not isinstance(v, str) or not v for k, v in requires.items()):
        raise ValueError('invalid plugin dependencies')
    optional_requires = manifest.get('optional_requires', {})
    if not isinstance(optional_requires, dict) or any(not PLUGIN_ID_PATTERN.fullmatch(k) or not isinstance(v, str) or not v for k, v in optional_requires.items()):
        raise ValueError('invalid optional plugin dependencies')
    mcp = {}
    mcp_path = root / 'mcp.json'
    if mcp_path.is_symlink():
        raise ValueError('plugin mcp.json cannot be a symlink')
    if mcp_path.is_file():
        from research_agent.foundation.plugin_mcp import validate_mcp
        mcp = validate_mcp(json.loads(mcp_path.read_text()))

    policy = manifest.get('mcp_policy', {})
    if not isinstance(policy, dict) or any(server not in mcp or not isinstance(rules, dict) or any(not name or effect not in ('read', 'external_write') for name, effect in rules.items()) for server, rules in policy.items()):
        raise ValueError('invalid MCP effect policy')
    mcp_config = manifest.get('mcp_config', {})
    if not isinstance(mcp_config, dict) or any(server not in mcp or not isinstance(section, str) or section not in config_sections for server, section in mcp_config.items()):
        raise ValueError('invalid MCP configuration binding')

    return {
        "schema_version": PLUGIN_SCHEMA,
        "id": plugin_id,
        "name": name,
        "version": version,
        "description": manifest.get("description", ""),
        "root": root,
        "manifest_path": manifest_path,
        "resources_path": resources_path,
        "resources": resources_files,
        "skills": skill_paths,
        "execution": execution_paths,
        "environments": environment_paths,
        "material_extensions": material_extensions,
        "config_sections": config_sections,
        "tools": tools,
        **declarations, "durable": durable, "requires": requires, "optional_requires": optional_requires, "mcp": mcp,
        "mcp_policy": policy, "mcp_config": mcp_config,
        "digest": "sha256:" + hashlib.sha256(resources_path.read_bytes()).hexdigest() if verify_resources else None,
    }


def _selection_root(directory: Path, selector: Path) -> Path | None:
    if selector.is_symlink():
        raise ValueError("plugin selector cannot be a symlink")
    selection = json.loads(selector.read_text())
    plugin_id = selector.stem
    if (not PLUGIN_ID_PATTERN.fullmatch(plugin_id) or not isinstance(selection, dict)
            or selection.get("schema_version") != "coragent-plugin-selection/1"
            or type(selection.get("enabled")) is not bool
            or not re.fullmatch(r"[a-f0-9]{64}", str(selection.get("digest", "")))):
        raise ValueError(f"invalid plugin selection: {plugin_id}")
    if not selection["enabled"]:
        return None
    return directory / ".versions" / plugin_id / selection["digest"]


def discover_plugin_roots(*, package_root=None, install_root=None, plugin_dirs=None,
                          strict=True, diagnostics=None) -> list[Path]:
    """Resolve explicit sources or installed immutable revisions. No implicit bundled plugins."""
    diagnostics = diagnostics if diagnostics is not None else []
    if plugin_dirs is None and install_root is not None:
        plugin_dirs = [Path(install_root).expanduser() / "plugins"]
    if plugin_dirs is None:
        env_dirs = os.environ.get(PLUGIN_DIRS_ENV)
        if env_dirs is not None:
            plugin_dirs = [item for item in env_dirs.split(os.pathsep) if item.strip()]
        else:
            selected = os.environ.get(INSTALL_ROOT_ENV)
            plugin_dirs = [Path(selected).expanduser() / "plugins"] if selected else []
    roots = []
    def failed(identity, error):
        if strict:
            raise error
        diagnostics.append({"id": str(identity), "state": "unavailable", "error": str(error)})
    for value in plugin_dirs:
        entry = Path(value).expanduser()
        try:
            if path_has_symlink(entry):
                raise ValueError(f"plugin search directory cannot contain symlinks: {entry}")
            if not entry.exists():
                continue
            if not entry.is_dir():
                raise ValueError("plugin search path must be a directory")
            if (entry / "plugin.json").exists():
                roots.append(entry.resolve())
                continue
            for child in sorted(entry.iterdir()):
                if child.name.startswith('.') or child.name == '__pycache__':
                    continue
                try:
                    if child.is_symlink():
                        raise ValueError("plugin directory cannot be a symlink")
                    if child.suffix == '.json' and child.is_file():
                        root = _selection_root(entry, child)
                        if root is not None:
                            roots.append(root)
                    elif child.is_dir() and (child / 'plugin.json').exists():
                        roots.append(child.resolve())
                except (OSError, ValueError) as error:
                    failed(child.stem, error)
        except (OSError, ValueError) as error:
            failed(entry.name or str(entry), error)
    return roots


def discover_plugins(*, package_root=None, install_root=None, plugin_dirs=None,
                     verify_resources=True, strict=True, diagnostics=None, use_session=True, cache_immutable=False):
    if use_session and plugin_dirs is None and install_root is None and os.environ.get('CORAGENT_SESSION_PLUGIN_LOCK'):
        from research_agent.foundation.plugin_sessions import restore_plugins
        plugins, binding = restore_plugins(os.environ['CORAGENT_SESSION_PLUGIN_LOCK'])
        if diagnostics is not None:
            diagnostics.extend(binding['diagnostics'])
        return plugins
    diagnostics = diagnostics if diagnostics is not None else []
    plugins, seen, conflicted = [], set(), set()
    for root in discover_plugin_roots(package_root=package_root, install_root=install_root,
                                     plugin_dirs=plugin_dirs, strict=strict, diagnostics=diagnostics):
        try:
            if cache_immutable and verify_resources:
                # Recheck selection and tree metadata on every call, reuse unchanged revision hashes.
                from research_agent.foundation.plugin_snapshot import verify_plugin as verify_revision
                plugin = verify_revision(root)
            else:
                plugin = verify_plugin(root, verify_resources=verify_resources)
            identity = plugin['id']
            if root.parent.parent.name == '.versions':
                if root.parent.name != identity or (plugin['digest'] is not None and root.name != plugin['digest'].removeprefix('sha256:')):
                    raise ValueError('plugin revision identity mismatch')
            if identity in seen:
                conflicted.add(identity)
                raise ValueError(f'duplicate plugin id: {identity}')
            seen.add(identity)
            plugins.append(plugin)
        except (OSError, ValueError) as error:
            if strict:
                raise
            diagnostics.append({'id': root.parent.name if root.parent.parent.name == '.versions' else root.name,
                                'state': 'unavailable', 'error': str(error)})
    available = {p['id']: p for p in plugins if p['id'] not in conflicted}
    # Remove dependants transitively; one invalid optional plugin never hides
    # unrelated healthy capabilities. Dependency cycles are rejected explicitly.
    def dependencies(identity, trail):
        if identity in trail:
            raise ValueError('plugin dependency cycle: ' + identity)
        for name, version in available[identity]['requires'].items():
            if name not in available or version != '*' and available[name]['version'] != version:
                raise ValueError('missing or incompatible plugin dependency: ' + name)
            dependencies(name, trail | {identity})
        for name, version in available[identity].get('optional_requires', {}).items():
            if name in available and version != '*' and available[name]['version'] != version:
                raise ValueError('incompatible optional plugin dependency: ' + name)
    for identity in list(available):
        try:
            dependencies(identity, set())
        except ValueError as error:
            if strict:
                raise
            available.pop(identity)
            diagnostics.append({'id': identity, 'state': 'unavailable', 'error': str(error)})
    ordered, visited = [], set()
    def append(identity):
        if identity in visited:
            return
        visited.add(identity)
        for required in available[identity]['requires']:
            append(required)
        ordered.append(available[identity])
    for identity in available:
        append(identity)
    return ordered


def discover_plugin_config_sections(*, package_root=None, install_root=None, plugin_dirs=None,
                                    strict=True, diagnostics=None):
    """Configuration identity is always (plugin ID, section), never a global name."""
    return {(plugin['id'], name): spec
            for plugin in discover_plugins(package_root=package_root, install_root=install_root,
                                           plugin_dirs=plugin_dirs, strict=strict, diagnostics=diagnostics)
            for name, spec in plugin['config_sections'].items()}


def load_verified_module(path: str | Path, expected_sha256: str, module_name: str):
    """Execute exactly the verified source bytes; never consult __pycache__ bytecode."""
    from research_agent.foundation.io import path_has_symlink

    source_path = Path(path)
    if path_has_symlink(source_path) or not source_path.is_file():
        raise ValueError(f"verified module must be a physical regular file without symlinks: {source_path}")
    data = source_path.read_bytes()
    if "sha256:" + hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError(f"verified module changed since integrity check: {source_path}")
    module = types.ModuleType(module_name)
    module.__file__ = str(source_path)
    sys.modules[module_name] = module
    exec(compile(data, str(source_path), "exec", dont_inherit=True), module.__dict__)
    return module


def validate_plugin_config_section(
    section_name: str,
    value: Any,
    plugin_id: str | None = None,
    *,
    spec: dict[str, Any] | None = None,
    package_root: str | Path | None = None,
    install_root: str | Path | None = None,
    plugin_dirs: Iterable[str | Path] | None = None,
) -> Any:
    """Validate a pack-owned configuration section using its declaring Plugin."""
    if spec is None:
        spec = discover_plugin_config_sections(
            package_root=package_root, install_root=install_root, plugin_dirs=plugin_dirs,
        ).get((plugin_id, section_name))
    if spec is None:
        raise ValueError(
            f"{section_name} configuration requires an installed Plugin declaring config_sections.{section_name}"
        )
    source = Path(spec['validator_path']).read_bytes()
    if 'sha256:' + hashlib.sha256(source).hexdigest() != spec['validator_sha256']:
        raise ValueError('plugin validator changed since integrity check')
    runner = """
import base64, contextlib, io, json, sys, types
request = json.load(sys.stdin)
module = types.ModuleType('coragent_plugin_validator')
module.__file__ = request['filename']
sys.modules[module.__name__] = module
with contextlib.redirect_stdout(io.StringIO()):
    exec(compile(base64.b64decode(request['source']), module.__file__, 'exec'), module.__dict__)
    result = getattr(module, request['function'])(request['value'])
print(json.dumps(result))
"""
    process = None
    try:
        process = subprocess.Popen([sys.executable, '-I', '-B', '-c', runner],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True,
            env={'PATH': os.defpath, 'PYTHONDONTWRITEBYTECODE': '1',
                 **({'TMPDIR': os.environ['TMPDIR']} if 'TMPDIR' in os.environ else {})})
        output, _ = process.communicate(json.dumps({'source': base64.b64encode(source).decode(),
            'filename': str(spec['validator_path']), 'function': spec['validator_function'], 'value': value}), timeout=10)
        if process.returncode != 0 or len(output) > 1024 * 1024:
            raise ValueError('plugin configuration validator failed')
        return json.loads(output)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        raise ValueError('plugin configuration validator unavailable') from error
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()



__all__ = [
    "INSTALL_ROOT_ENV",
    "PLUGIN_DIRS_ENV",
    "PLUGIN_ID_PATTERN",
    "PLUGIN_SCHEMA",
    "RESOURCES_SCHEMA",
    "discover_plugin_config_sections",
    "discover_plugin_roots",
    "discover_plugins",
    "load_verified_module",
    "validate_plugin_config_section",
    "verify_plugin",
]
