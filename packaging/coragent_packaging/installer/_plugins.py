"""Install immutable plugin revisions and atomically select their active version."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
import signal
import subprocess
import sys

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.configuration.configuration import atomic_write
from research_agent.foundation.plugins import (
    PLUGIN_ID_PATTERN, discover_plugins, verify_plugin,
)
from research_agent.foundation.path_safety import path_has_symlink
from research_agent.foundation.plugin_manifest import portable_manifest
from coragent_packaging.installer import _configuration

ROOT = Path(__file__).resolve().parents[3]


def _safe_extract_archive(archive: Path, destination: Path) -> Path:
    with tarfile.open(archive, 'r:*') as tar:
        for member in tar:
            rel = PurePosixPath(member.name)
            if member.issym() or member.islnk() or member.isdev() or rel.is_absolute() or '..' in rel.parts:
                raise ValueError('plugin archive contains unsafe entry')
            target = destination / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with tar.extractfile(member) as source, target.open('wb') as out:
                    shutil.copyfileobj(source, out)
                target.chmod(0o700 if member.mode & 0o111 else 0o600)
    if any((destination / name).is_file() for name in ('plugin.json', 'SKILL.md')):
        return destination
    children = list(destination.iterdir())
    if len(children) == 1 and children[0].is_dir() and any((children[0] / name).is_file() for name in ('plugin.json', 'SKILL.md')):
        return children[0]
    raise ValueError('plugin archive needs one plugin or Skill root')


def _wrap_skill(source, destination):
    # A plain Skill needs no plugin SDK or hand-maintained inventory.
    text = (source / 'SKILL.md').read_text()
    match = re.search(r'^name:\s*([a-z][a-z0-9-]{0,31})\s*$', text, re.M)
    if not match:
        raise ValueError('standalone Skill requires a valid name in its frontmatter')
    for path in source.rglob('*'):
        if path.is_symlink():
            raise ValueError('standalone Skill cannot contain symlinks')
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
    metadata = portable_manifest(match[1], skills=['.'])
    (destination / 'plugin.json').write_text(json.dumps(metadata, indent=2) + '\n')
    inventory = {p.relative_to(destination).as_posix(): 'sha256:' + hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(destination.rglob('*')) if p.is_file() and p.relative_to(destination).as_posix() != 'resources.json'}
    (destination / 'resources.json').write_text(json.dumps({'schema_version': 'coragent-resources/1', 'files': inventory}, indent=2) + '\n')
    return destination


def resolve_plugin_source(spec, *, source_root=None):
    value = str(spec).strip()
    if not value:
        raise ValueError('plugin source is required')
    raw = Path(value).expanduser()
    if PLUGIN_ID_PATTERN.fullmatch(value) and not raw.exists():
        raw = Path(source_root or ROOT) / 'packs' / value
    if path_has_symlink(raw):
        raise ValueError('plugin source cannot contain symlinks')
    source = raw.resolve()
    temporary = None
    try:
        if source.is_file() and source.name.endswith(('.tar', '.tar.gz', '.tgz')):
            temporary = tempfile.TemporaryDirectory(prefix='coragent-plugin-')
            extract = Path(temporary.name) / 'extract'
            extract.mkdir()
            source = _safe_extract_archive(source, extract)
        if not source.is_dir():
            raise ValueError('plugin source must be a directory or tar archive')
        if not (source / 'plugin.json').is_file():
            if not (source / 'SKILL.md').is_file():
                raise ValueError('plugin.json or SKILL.md is required')
            temporary = temporary or tempfile.TemporaryDirectory(prefix='coragent-skill-')
            source = _wrap_skill(source, Path(temporary.name) / 'plugin')
        verify_plugin(source)
        return source, temporary
    except BaseException:
        if temporary:
            temporary.cleanup()
        raise


@contextlib.contextmanager
def resolve_preview_plugin_dirs(specs, *, install_root=None, source_root=None):
    """Keep archive/Skill resources alive for the entire planning operation."""
    with contextlib.ExitStack() as stack:
        selected = {}
        for spec in specs or []:
            root, temporary = resolve_plugin_source(spec, source_root=source_root)
            if temporary:
                stack.callback(temporary.cleanup)
            plugin = verify_plugin(root)
            if plugin['id'] in selected:
                raise ValueError('duplicate plugin requested: ' + plugin['id'])
            selected[plugin['id']] = root
        # Planning paths are materialized into a persistent installation staging
        # directory by the caller if provisioning must outlive this context.
        for plugin in discover_plugins(install_root=install_root, strict=False):
            selected.setdefault(plugin['id'], plugin['root'])
        yield list(selected.values())


def _selector(layout, plugin_id):
    if not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        raise ValueError('invalid plugin id')
    path = layout.plugins / (plugin_id + '.json')
    if path_has_symlink(path):
        raise ValueError('plugin selection cannot contain symlinks')
    return path


def _publish_selection(layout, plugin_id, selection):
    selector = _selector(layout, plugin_id)
    if selection is not None and (selection.get('schema_version') != 'coragent-plugin-selection/1'
            or type(selection.get('enabled')) is not bool
            or not re.fullmatch(r'[a-f0-9]{64}', str(selection.get('digest', '')))):
        raise ValueError('invalid plugin selection')
    previous = selector.read_text() if selector.exists() else None
    if selection is None or not selection.get('enabled'):
        active_before = discover_plugins(plugin_dirs=[layout.plugins], strict=False, use_session=False)
        dependants = sorted(
            p['id'] for p in active_before
            if p['id'] != plugin_id and plugin_id in p.get('requires', {})
        )
        if dependants:
            raise ValueError(f"plugin {plugin_id} is required by enabled plugin(s): {', '.join(dependants)}")
    try:
        if selection is None:
            selector.unlink(missing_ok=True)
        else:
            atomic_write(selector, json.dumps(selection, indent=2) + '\n')
        # Validate only the selected plugin; a broken unrelated plugin must not
        # prevent installing, disabling or removing a healthy one.
        if selection and selection['enabled']:
            from research_agent.foundation.plugins import validate_plugin_config_section
            revision = layout.plugins / '.versions' / plugin_id / selection['digest']
            plugin = verify_plugin(revision)
            if plugin['id'] != plugin_id or plugin['digest'] != 'sha256:' + selection['digest']:
                raise ValueError('plugin revision identity mismatch')
            if plugin.get('requires'):
                dep_diagnostics = []
                active_now = discover_plugins(
                    plugin_dirs=[layout.plugins], strict=False, diagnostics=dep_diagnostics, use_session=False
                )
                if plugin_id not in {p['id'] for p in active_now}:
                    reason = next(
                        (d.get('error') for d in dep_diagnostics if d.get('id') == plugin_id),
                        'missing or incompatible plugin dependency',
                    )
                    raise ValueError(f'plugin {plugin_id} dependency check failed: {reason}')
            configured = layout.configuration.read().get('plugins', {}).get(plugin_id, {})
            if set(configured) - plugin['config_sections'].keys():
                raise ValueError('unknown plugin configuration section')
            for name, value in configured.items():
                try:
                    validate_plugin_config_section(name, layout.configuration.resolve_credentials(value),
                                                   spec=plugin['config_sections'][name])
                except (OSError, ValueError, TypeError, KeyError) as error:
                    raise ValueError(f'plugin {plugin_id} configuration is invalid: {name}') from error
        layout.materialize()
    except BaseException:
        if previous is None:
            selector.unlink(missing_ok=True)
        else:
            atomic_write(selector, previous)
        raise


def install_plugin(install_root, spec, *, source_root=None):
    """Publish a selection only after verifying a complete immutable revision.

    Caller holds the installation publication lock. Old revisions remain so
    existing Workers and submitted Jobs retain their pinned resources.
    """
    layout = app_paths(install_root).initialize()
    source, temporary = resolve_plugin_source(spec, source_root=source_root)
    try:
        plugin = verify_plugin(source)
        digest = plugin['digest'].removeprefix('sha256:')
        target = layout.plugins / '.versions' / plugin['id'] / digest
        if path_has_symlink(target):
            raise ValueError('plugin revision cannot contain symlinks')
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(target.parent.parent, 0o700)
        os.chmod(target.parent, 0o700)
        if not target.exists():
            with tempfile.TemporaryDirectory(prefix='.stage-', dir=target.parent) as directory:
                stage = Path(directory) / 'plugin'
                shutil.copytree(source, stage, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
                verify_plugin(stage)
                stage.rename(target)
        verified = verify_plugin(target)
        if verified['digest'] != plugin['digest']:
            raise ValueError('plugin revision digest mismatch')
        selection = {'schema_version': 'coragent-plugin-selection/1', 'enabled': True, 'digest': digest}
        _publish_selection(layout, plugin['id'], selection)
        return {'id': plugin['id'], 'name': plugin['name'], 'version': plugin['version'],
                'digest': plugin['digest'], 'path': str(target),
                'execution_count': len(plugin['execution']), 'environment_count': len(plugin['environments'])}
    finally:
        if temporary:
            temporary.cleanup()


def remove_plugin(install_root, plugin_id):
    layout = app_paths(install_root)
    selector = _selector(layout, plugin_id)
    existed = selector.exists()
    _publish_selection(layout, plugin_id, None)
    return {'id': plugin_id, 'removed': existed, 'retained_revisions': True}


def set_enabled(install_root, plugin_id, enabled):
    layout = app_paths(install_root)
    selector = _selector(layout, plugin_id)
    selection = json.loads(selector.read_text())
    selection['enabled'] = enabled
    _publish_selection(layout, plugin_id, selection)
    return {'id': plugin_id, 'enabled': enabled}


def _collect_adapter_pins(node, versions_root: Path, referenced: set[tuple[str, str]], keep_all_ids: set[str]) -> None:
    if isinstance(node, dict):
        pin = node.get('adapter_pin')
        if isinstance(pin, dict):
            root_val = pin.get('root')
            digest_val = pin.get('digest')
            if isinstance(root_val, str) and root_val:
                p = Path(root_val)
                if p.parent.parent == versions_root:
                    referenced.add((p.parent.name, p.name))
            if isinstance(digest_val, str) and digest_val.startswith('sha256:') and isinstance(node.get('adapter'), str):
                referenced.add((node['adapter'].rpartition('.')[0], digest_val[7:]))
        for val in node.values():
            _collect_adapter_pins(val, versions_root, referenced, keep_all_ids)
    elif isinstance(node, list):
        for item in node:
            _collect_adapter_pins(item, versions_root, referenced, keep_all_ids)


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob('*'):
        try:
            if not item.is_symlink() and item.is_file():
                total += item.lstat().st_size
        except OSError:
            pass
    return total


def gc_plugins(install_root, *, dry_run: bool = False):
    """Remove unreferenced immutable plugin revisions under plugins/.versions/.

    Retains every revision referenced by:
    - active or disabled plugin selectors (plugins/*.json),
    - persisted session bindings (sessions/*/*/extensions.json),
    - managed resource pins (state/installation/resources.json),
    - recorded workspace job adapter_pin entries.
    """
    layout = app_paths(install_root)
    versions_root = layout.plugins / '.versions'
    if not versions_root.is_dir() or path_has_symlink(versions_root):
        return {'ok': True, 'dry_run': dry_run, 'install_root': str(layout.root),
                'kept': [], 'removed': [], 'reclaimed_bytes': 0}

    referenced: set[tuple[str, str]] = set()
    keep_all_ids: set[str] = set()

    # 1. Plugin selectors (both enabled and disabled).
    for selector in sorted(layout.plugins.glob('*.json')):
        if selector.is_symlink():
            keep_all_ids.add(selector.stem)
            continue
        try:
            doc = json.loads(selector.read_text(encoding='utf-8'))
            digest = doc.get('digest')
            if isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest):
                referenced.add((selector.stem, digest))
            else:
                keep_all_ids.add(selector.stem)
        except (OSError, ValueError):
            keep_all_ids.add(selector.stem)

    # 2. Session plugin bindings. Fail closed if any binding is unreadable so GC
    #    never destroys revisions needed to recover a damaged session.
    if layout.sessions.is_dir():
        for ext_file in sorted(layout.sessions.glob('*/*/extensions.json')):
            if ext_file.is_symlink() or not ext_file.is_file():
                raise ValueError(f'cannot gc plugins while session binding is invalid: {ext_file}')
            try:
                binding = json.loads(ext_file.read_text(encoding='utf-8'))
            except (OSError, ValueError) as error:
                raise ValueError(f'cannot gc plugins while session binding is unreadable: {ext_file}') from error
            if not isinstance(binding, dict) or not isinstance(binding.get('plugins'), list):
                raise ValueError(f'cannot gc plugins while session binding is corrupt: {ext_file}')
            for row in binding['plugins']:
                if not isinstance(row, dict):
                    raise ValueError(f'cannot gc plugins while session binding is corrupt: {ext_file}')
                pid = row.get('id')
                dig = row.get('digest')
                if isinstance(pid, str) and isinstance(dig, str) and dig.startswith('sha256:'):
                    referenced.add((pid, dig[7:]))
                root_val = row.get('root')
                if isinstance(root_val, str) and root_val:
                    p = Path(root_val)
                    if p.parent.parent == versions_root:
                        referenced.add((p.parent.name, p.name))

    # 3. Managed resource pins.
    resources_file = layout.state / 'installation/resources.json'
    if resources_file.exists() or resources_file.is_symlink():
        if resources_file.is_symlink() or not resources_file.is_file():
            raise ValueError(f'cannot gc plugins while resource registry is invalid: {resources_file}')
        try:
            res_doc = json.loads(resources_file.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise ValueError(f'cannot gc plugins while resource registry is unreadable: {resources_file}') from error
        instances = res_doc.get('instances') if isinstance(res_doc, dict) else None
        if not isinstance(instances, dict):
            raise ValueError(f'cannot gc plugins while resource registry is corrupt: {resources_file}')
        for row in instances.values():
            if not isinstance(row, dict):
                continue
            prov = row.get('provider')
            if isinstance(prov, str) and '.' in prov:
                pid = prov.rpartition('.')[0]
                for field in ('plugin_digest', 'previous_plugin_digest'):
                    dig = row.get(field)
                    if isinstance(dig, str) and dig.startswith('sha256:'):
                        referenced.add((pid, dig[7:]))

    # 4. Recorded job adapter pins across workspaces.
    if layout.workspace_root.is_dir():
        for exec_file in sorted(layout.workspace_root.glob('*/operations/executions/*.json')):
            if exec_file.is_symlink() or not exec_file.is_file():
                continue
            try:
                record = json.loads(exec_file.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            _collect_adapter_pins(record, versions_root, referenced, keep_all_ids)

    kept: list[str] = []
    removed: list[str] = []
    reclaimed_bytes = 0
    for plugin_dir in sorted(versions_root.iterdir()):
        if not plugin_dir.is_dir() or plugin_dir.is_symlink() or plugin_dir.name.startswith('.'):
            continue
        pid = plugin_dir.name
        for rev_dir in sorted(plugin_dir.iterdir()):
            if not rev_dir.is_dir() or rev_dir.is_symlink() or rev_dir.name.startswith('.'):
                continue
            rev_id = f'{pid}/{rev_dir.name}'
            if pid in keep_all_ids or (pid, rev_dir.name) in referenced:
                kept.append(rev_id)
                continue
            reclaimed_bytes += _dir_size(rev_dir)
            removed.append(rev_id)
            if not dry_run:
                shutil.rmtree(rev_dir)
        if not dry_run:
            try:
                if not any(plugin_dir.iterdir()):
                    plugin_dir.rmdir()
            except OSError:
                pass

    return {
        'ok': True,
        'dry_run': dry_run,
        'install_root': str(layout.root),
        'kept': kept,
        'removed': removed,
        'reclaimed_bytes': reclaimed_bytes,
    }


def list_plugins(install_root):
    layout = app_paths(install_root)
    diagnostics = []
    plugins = discover_plugins(plugin_dirs=[layout.plugins], strict=False, diagnostics=diagnostics)
    result = [{'id': p['id'], 'name': p['name'], 'version': p['version'], 'digest': p['digest'],
               'path': str(p['root']), 'state': 'enabled', 'execution_count': len(p['execution']),
               'environment_count': len(p['environments'])} for p in plugins]
    for selector in sorted(layout.plugins.glob('*.json')):
        if selector.is_symlink():
            continue
        try:
            if json.loads(selector.read_text()).get('enabled') is False:
                result.append({'id': selector.stem, 'state': 'disabled'})
        except (OSError, ValueError):
            pass
    return sorted([*result, *diagnostics], key=lambda row: row['id'])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='install.sh plugin', description='Manage optional CoRAgent plugins.')
    sub = parser.add_subparsers(dest='action', required=True)
    pack = sub.add_parser('pack', help='Build an independently installable verified archive.')
    pack.add_argument('source')
    pack.add_argument('--output', type=Path, required=True)
    run = sub.add_parser('run', help='Run an explicitly declared plugin command.')
    run.add_argument('--install-root', default=os.environ.get('CORAGENT_INSTALL_ROOT'))
    run.add_argument('plugin')
    run.add_argument('command')
    run.add_argument('arguments', nargs=argparse.REMAINDER)
    for action in ('list', 'install', 'remove', 'enable', 'disable', 'gc'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--install-root', default=os.environ.get('CORAGENT_INSTALL_ROOT'))
        cmd.add_argument('--config')
        cmd.add_argument('--json', action='store_true')
        if action not in ('list', 'gc'):
            cmd.add_argument('plugin')
        if action != 'list':
            cmd.add_argument('--dry-run', action='store_true')
        if action == 'install':
            cmd.add_argument('--source-root')
    return parser.parse_args(argv)


def _active_package_root(layout) -> Path:
    installed = layout.current / 'agent'
    if (installed / 'package.json').is_file():
        return installed.resolve()
    return ROOT


def _managed_python(layout) -> tuple[str, bool]:
    manifest = layout.runtime_home / 'env.json'
    if manifest.is_file() and not manifest.is_symlink():
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            candidate = data.get('python_executable')
            if isinstance(candidate, str) and candidate and Path(candidate).is_file():
                return str(Path(candidate)), True
    return sys.executable, False


def _is_scrubbed_run_env(key: str) -> bool:
    upper = key.upper()
    if upper in {'NODE_OPTIONS', 'PYTHONSTARTUP', 'PYTHONHOME', 'CORAGENT_SESSION_PLUGIN_LOCK'}:
        return True
    if upper.startswith(('LD_', 'DYLD_', 'AWS_', 'OPENAI_', 'ANTHROPIC_', 'GEMINI_', 'GITHUB_TOKEN', 'GH_TOKEN', 'GOOGLE_API_KEY')):
        return True
    return upper.endswith(('_SECRET', '_TOKEN', '_PASSWORD', '_API_KEY', '_PRIVATE_KEY', '_CREDENTIAL'))


def _plugin_run_env(layout, selected, *, package_root: Path, using_managed_python: bool) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not _is_scrubbed_run_env(key)}
    if using_managed_python:
        env.pop('PYTHONPATH', None)
    env.update({
        'CORAGENT_INSTALL_ROOT': str(layout.root),
        'CORAGENT_PLUGIN_ROOT': str(selected['root']),
        'CORAGENT_PACKAGE_ROOT': str(package_root),
        'CORAGENT_PLUGIN_CONFIG_ROOT': str(layout.generated / 'plugins'),
        'CORAGENT_PLUGIN_DATA_ROOT': str(layout.state / 'plugins'),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONNOUSERSITE': '1',
    })
    return env


def main(argv=None):
    args = parse_args(argv)
    if args.action == 'pack':
        source, temporary = resolve_plugin_source(args.source)
        try:
            plugin = verify_plugin(source)
            output = args.output.expanduser().absolute()
            if output.is_relative_to(source) or path_has_symlink(output):
                raise ValueError('plugin archive must be outside its source and not a symlink')
            names = sorted([*plugin['resources'], plugin['resources_path'].relative_to(source).as_posix()])
            if any(set(PurePosixPath(name).parts) & {'local_debug', '.git', 'node_modules', '__pycache__'} for name in names):
                raise ValueError('plugin archive contains private or development files')
            with output.open('xb') as stream:
                try:
                    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
                        for name in names:
                            archive.add(source / name, arcname=plugin['id'] + '/' + name, recursive=False)
                except BaseException:
                    output.unlink(missing_ok=True)
                    raise
            print(json.dumps({'id': plugin['id'], 'digest': plugin['digest'], 'archive': str(output)}))
            return 0
        finally:
            if temporary:
                temporary.cleanup()
    layout = app_paths(args.install_root, config_file=getattr(args, 'config', None))
    if args.action == 'run':
        selected = next((p for p in discover_plugins(install_root=layout.root, strict=False) if p['id'] == args.plugin), None)
        if selected is None or args.command not in selected['commands']:
            raise ValueError('plugin command is not enabled')
        declaration = selected['commands'][args.command]
        python, using_managed = _managed_python(layout)
        package_root = _active_package_root(layout)
        command = [python if arg == '{python}' else str(selected['root'] / arg[9:]) if arg.startswith('{plugin}/') else arg for arg in declaration['command']]
        arguments = args.arguments[1:] if args.arguments[:1] == ['--'] else args.arguments
        process = subprocess.Popen(
            [*command, *arguments],
            start_new_session=True,
            env=_plugin_run_env(layout, selected, package_root=package_root, using_managed_python=using_managed),
        )
        try:
            return process.wait(timeout=declaration.get('timeout_seconds', 180))
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    if args.action == 'list':
        print(json.dumps({'install_root': str(layout.root), 'plugins': list_plugins(layout.root)}, indent=2))
        return 0
    if args.action == 'gc':
        if args.dry_run:
            result = gc_plugins(layout.root, dry_run=True)
        else:
            with _configuration.locked_publication(layout.root):
                result = gc_plugins(layout.root, dry_run=False)
        print(json.dumps(result, indent=2))
        return 0
    if args.dry_run:
        result = {'action': args.action, 'plugin': args.plugin, 'dry_run': True}
        if args.action == 'install':
            source, temporary = resolve_plugin_source(args.plugin, source_root=args.source_root)
            try:
                plugin = verify_plugin(source)
                result.update(id=plugin['id'], version=plugin['version'], digest=plugin['digest'])
            finally:
                if temporary:
                    temporary.cleanup()
        print(json.dumps(result, indent=2))
        return 0
    with _configuration.locked_publication(layout.root):
        if args.action == 'install':
            result = install_plugin(layout.root, args.plugin, source_root=args.source_root)
        elif args.action == 'remove':
            result = remove_plugin(layout.root, args.plugin)
        else:
            result = set_enabled(layout.root, args.plugin, args.action == 'enable')
    print(json.dumps({'ok': True, **result}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
