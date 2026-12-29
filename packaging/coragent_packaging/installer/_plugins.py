"""Install immutable plugin revisions and atomically select their active version."""
from __future__ import annotations

import argparse
import contextlib
import gzip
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
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.configuration.configuration import atomic_write
from research_agent.foundation.plugins import (
    PLUGIN_ID_PATTERN, discover_plugins, verify_plugin,
)
from research_agent.foundation.path_safety import path_has_symlink, physical_path
from research_agent.foundation.plugin_manifest import portable_manifest
from coragent_packaging.installer import _configuration

ROOT = Path(__file__).resolve().parents[3]


MAX_PLUGIN_MEMBERS = 10000
MAX_PLUGIN_MEMBER_BYTES = 64 * 1024 * 1024
MAX_PLUGIN_TOTAL_BYTES = 256 * 1024 * 1024
MAX_PLUGIN_PATH_BYTES = 1024
MAX_PLUGIN_EXT_HEADER_BYTES = 64 * 1024
MAX_PLUGIN_EXT_CHAIN_DEPTH = 4

_EXTENSION_HEADER_TYPES = frozenset({
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.GNUTYPE_LONGNAME,
})
_ALLOWED_TAR_TYPES = frozenset({
    tarfile.REGTYPE,
    tarfile.AREGTYPE,
    tarfile.DIRTYPE,
}) | _EXTENSION_HEADER_TYPES


class _BudgetedPluginTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # tarfile consumes PAX/GNU extension payloads before yielding a member.
        # Charge every raw header here, before that payload can be allocated.
        count, total = getattr(archive, '_plugin_budget', (0, 0))
        count += 1
        total += self.size
        if (count > MAX_PLUGIN_MEMBERS or self.size < 0 or self.size > MAX_PLUGIN_MEMBER_BYTES
                or total > MAX_PLUGIN_TOTAL_BYTES):
            raise ValueError('plugin archive exceeds extraction budget')
        archive._plugin_budget = count, total
        if self.type not in _ALLOWED_TAR_TYPES:
            raise ValueError('plugin archive contains unsafe entry')
        if self.type in _EXTENSION_HEADER_TYPES:
            depth = getattr(archive, '_plugin_ext_depth', 0) + 1
            if depth > MAX_PLUGIN_EXT_CHAIN_DEPTH:
                raise ValueError('plugin archive exceeds extension header depth')
            if self.size > min(MAX_PLUGIN_EXT_HEADER_BYTES, MAX_PLUGIN_MEMBER_BYTES):
                raise ValueError('plugin archive exceeds extraction budget')
            archive._plugin_ext_depth = depth
        else:
            archive._plugin_ext_depth = 0
        return super()._proc_member(archive)

    def _proc_gnusparse_00(self, next, raw_headers):
        raise ValueError('plugin archive contains unsafe sparse extension')

    def _proc_gnusparse_01(self, next, pax_headers):
        raise ValueError('plugin archive contains unsafe sparse extension')

    def _proc_gnusparse_10(self, next, pax_headers, tarfile):
        raise ValueError('plugin archive contains unsafe sparse extension')

    def _apply_pax_info(self, pax_headers, encoding, errors):
        if any(key.startswith('GNU.sparse.') for key in pax_headers):
            raise ValueError('plugin archive contains unsafe sparse extension')
        return super()._apply_pax_info(pax_headers, encoding, errors)


def _safe_extract_archive(archive: Path, destination: Path) -> Path:
    with tarfile.open(archive, 'r:*', tarinfo=_BudgetedPluginTarInfo) as tar:
        members, seen, file_paths, dir_paths, total = [], set(), set(), set(), 0
        # Validate the whole bounded inventory before writing any payload.
        for member in tar:
            if any(key.startswith('GNU.sparse.') for key in (member.pax_headers or {})):
                raise ValueError('plugin archive contains unsafe sparse extension')
            if member.isdir() and member.name in {'.', './'}:
                continue
            rel = PurePosixPath(member.name)
            if (not (member.isdir() or member.isfile()) or rel.is_absolute() or '..' in rel.parts
                    or not rel.parts or '\\' in member.name or '\x00' in member.name
                    or len(member.name.encode()) > MAX_PLUGIN_PATH_BYTES):
                raise ValueError('plugin archive contains unsafe entry')
            if rel in seen:
                raise ValueError('plugin archive contains duplicate entry')
            ancestors = [parent for parent in rel.parents if parent != PurePosixPath('.')]
            if member.isdir():
                if rel in file_paths or any(parent in file_paths for parent in ancestors):
                    raise ValueError('plugin archive contains conflicting entry')
                dir_paths.add(rel)
                dir_paths.update(ancestors)
            else:
                if rel in dir_paths or any(parent in file_paths for parent in ancestors):
                    raise ValueError('plugin archive contains conflicting entry')
                file_paths.add(rel)
                dir_paths.update(ancestors)
            seen.add(rel)
            total += member.size
            if (len(seen) > MAX_PLUGIN_MEMBERS or member.size < 0 or member.size > MAX_PLUGIN_MEMBER_BYTES
                    or total > MAX_PLUGIN_TOTAL_BYTES):
                raise ValueError('plugin archive exceeds extraction budget')
            members.append((member, rel))
        copied = 0
        for member, rel in members:
            target = destination / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
            else:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                size = 0
                with tar.extractfile(member) as source, target.open('xb') as out:
                    while block := source.read(min(1024 * 1024, member.size - size + 1)):
                        size += len(block)
                        copied += len(block)
                        if size > member.size or copied > MAX_PLUGIN_TOTAL_BYTES:
                            raise ValueError('plugin archive exceeds extraction budget')
                        out.write(block)
                if size != member.size:
                    raise ValueError('plugin archive has truncated entry')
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


_RELEASE_MANIFEST_SCHEMA = 'coragent-plugins-release/1'
_RELEASE_ARCHIVE_NAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,128}\.(tar\.gz|tgz)$')
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024


def _normalize_sha256(value: str) -> str:
    raw = str(value).strip().lower()
    if raw.startswith('sha256:'):
        raw = raw[7:]
    if not re.fullmatch(r'[a-f0-9]{64}', raw):
        raise ValueError('expected SHA-256 must be a 64-character lowercase hex digest')
    return raw


def _validate_release_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or '').strip('[]').lower()
    loopback = host in {'127.0.0.1', '::1', 'localhost'}
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and loopback):
        raise ValueError('plugin release URL must use HTTPS except on loopback')
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not host:
        raise ValueError('plugin release URL must not contain credentials, query, or fragment')
    return url.rstrip('/')


def _default_release_url(release_version: str | None = None) -> str:
    override = os.environ.get('CORAGENT_PLUGIN_RELEASE_URL', '').strip()
    if override:
        return override
    version = release_version
    if not version:
        pkg_json = ROOT / 'package.json'
        if not pkg_json.is_file():
            raise ValueError('cannot determine CoRAgent version for plugin release download; specify --release-version or --release-url')
        version = json.loads(pkg_json.read_text(encoding='utf-8')).get('version')
    if not isinstance(version, str) or not version or any(ch in version for ch in '/\\ \t\r\n'):
        raise ValueError('invalid release version for plugin download')
    tag = version if version.startswith('v') else 'v' + version
    return f'https://github.com/iawnix/coragent/releases/download/{tag}'


def _download_bounded(url: str, *, max_bytes: int, timeout: int = 30) -> bytes:
    _validate_release_url(url)
    request = Request(url, headers={'User-Agent': 'coragent-plugin-installer/1'})
    with urlopen(request, timeout=timeout) as response:
        _validate_release_url(response.geturl())
        chunks = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError('downloaded plugin artifact exceeds size limit')
            chunks.append(chunk)
        return b''.join(chunks)


def _fetch_release_plugin(
    plugin_id: str,
    *,
    release_url: str | None = None,
    release_version: str | None = None,
    expected_sha256: str | None = None,
) -> tuple[Path, tempfile.TemporaryDirectory]:
    if not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        raise ValueError('invalid plugin id')
    base = _validate_release_url(release_url or _default_release_url(release_version))
    manifest_raw = _download_bounded(base + '/coragent-plugins-manifest.json', max_bytes=_MAX_MANIFEST_BYTES)
    manifest = json.loads(manifest_raw.decode('utf-8'))
    if not isinstance(manifest, dict) or manifest.get('schema_version') != _RELEASE_MANIFEST_SCHEMA or not isinstance(manifest.get('plugins'), dict):
        raise ValueError('invalid official plugins release manifest')
    entry = manifest['plugins'].get(plugin_id)
    if not isinstance(entry, dict) or entry.get('id') != plugin_id:
        raise ValueError(f'official plugin {plugin_id!r} is not listed in release manifest')
    filename = entry.get('filename')
    if not isinstance(filename, str) or not _RELEASE_ARCHIVE_NAME_RE.fullmatch(filename) or '..' in filename:
        raise ValueError('invalid plugin archive filename in release manifest')
    manifest_sha = _normalize_sha256(entry.get('sha256', ''))
    manifest_digest = entry.get('digest')
    if not isinstance(manifest_digest, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', manifest_digest):
        raise ValueError('invalid plugin resource digest in release manifest')
    if expected_sha256 is not None and _normalize_sha256(expected_sha256) != manifest_sha:
        raise ValueError('release manifest SHA-256 does not match --expected-sha256')

    archive_bytes = _download_bounded(base + '/' + filename, max_bytes=_MAX_ARCHIVE_BYTES)
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()
    if actual_sha != manifest_sha:
        raise ValueError(f'downloaded plugin archive SHA-256 mismatch for {plugin_id}')

    temporary = tempfile.TemporaryDirectory(prefix='coragent-plugin-release-')
    try:
        archive_path = Path(temporary.name) / filename
        archive_path.write_bytes(archive_bytes)
        extract = Path(temporary.name) / 'extract'
        extract.mkdir(mode=0o700)
        source = _safe_extract_archive(archive_path, extract)
        verified = verify_plugin(source)
        if verified['id'] != plugin_id or verified['digest'] != manifest_digest:
            raise ValueError(f'downloaded plugin {plugin_id} content digest mismatch')
        return source, temporary
    except BaseException:
        temporary.cleanup()
        raise


def pack_plugin(source_spec, output_path: Path, *, source_root=None) -> dict[str, str]:
    """Build a reproducible verified .tar.gz archive for a plugin or standalone Skill."""
    source, temporary = resolve_plugin_source(source_spec, source_root=source_root)
    try:
        plugin = verify_plugin(source)
        output = Path(output_path).expanduser().absolute()
        if output.is_relative_to(source) or path_has_symlink(output):
            raise ValueError('plugin archive must be outside its source and not a symlink')
        names = sorted([*plugin['resources'], plugin['resources_path'].relative_to(source).as_posix()])
        if any(set(PurePosixPath(name).parts) & {'local_debug', '.git', 'node_modules', '__pycache__'} for name in names):
            raise ValueError('plugin archive contains private or development files')

        def _normalize_tarinfo(info: tarfile.TarInfo) -> tarfile.TarInfo:
            info.uid = 0
            info.gid = 0
            info.uname = ''
            info.gname = ''
            info.mtime = 0
            info.mode = 0o755 if (info.mode & 0o111) else 0o644
            return info

        with output.open('xb') as stream:
            try:
                with gzip.GzipFile(filename='', mode='wb', fileobj=stream, mtime=0) as gz:
                    with tarfile.open(fileobj=gz, mode='w', format=tarfile.PAX_FORMAT) as archive:
                        for name in names:
                            archive.add(source / name, arcname=plugin['id'] + '/' + name, recursive=False, filter=_normalize_tarinfo)
            except BaseException:
                output.unlink(missing_ok=True)
                raise
        return {'id': plugin['id'], 'version': plugin['version'], 'digest': plugin['digest'], 'archive': str(output)}
    finally:
        if temporary:
            temporary.cleanup()


def resolve_plugin_source(
    spec,
    *,
    source_root=None,
    release_url: str | None = None,
    release_version: str | None = None,
    expected_sha256: str | None = None,
):
    value = str(spec).strip()
    if not value:
        raise ValueError('plugin source is required')
    raw = Path(value).expanduser()
    if PLUGIN_ID_PATTERN.fullmatch(value) and not raw.exists():
        explicit_release = bool(release_url or release_version or os.environ.get('CORAGENT_PLUGIN_RELEASE_URL', '').strip())
        local_pack = Path(source_root or ROOT) / 'packs' / value
        if explicit_release or (source_root is None and not local_pack.exists() and not (ROOT / 'packs').is_dir()):
            return _fetch_release_plugin(
                value,
                release_url=release_url,
                release_version=release_version,
                expected_sha256=expected_sha256,
            )
        raw = local_pack
    if path_has_symlink(raw):
        raise ValueError('plugin source cannot contain symlinks')
    source = raw.resolve()
    temporary = None
    try:
        if source.is_file() and source.name.endswith(('.tar', '.tar.gz', '.tgz')):
            if expected_sha256 is not None:
                actual_sha = hashlib.sha256(source.read_bytes()).hexdigest()
                if actual_sha != _normalize_sha256(expected_sha256):
                    raise ValueError('plugin archive SHA-256 does not match --expected-sha256')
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


def install_plugin(
    install_root,
    spec,
    *,
    source_root=None,
    release_url: str | None = None,
    release_version: str | None = None,
    expected_sha256: str | None = None,
    config_file=None,
):
    """Publish a selection only after verifying a complete immutable revision.

    Caller holds the installation publication lock. Old revisions remain so
    existing Workers and submitted Jobs retain their pinned resources.
    """
    layout = app_paths(install_root, config_file=config_file).initialize()
    source, temporary = resolve_plugin_source(
        spec,
        source_root=source_root,
        release_url=release_url,
        release_version=release_version,
        expected_sha256=expected_sha256,
    )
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


def remove_plugin(install_root, plugin_id, *, config_file=None):
    layout = app_paths(install_root, config_file=config_file)
    selector = _selector(layout, plugin_id)
    existed = selector.exists()
    _publish_selection(layout, plugin_id, None)
    return {'id': plugin_id, 'removed': existed, 'retained_revisions': True}


def set_enabled(install_root, plugin_id, enabled, *, config_file=None):
    layout = app_paths(install_root, config_file=config_file)
    selector = _selector(layout, plugin_id)
    selection = json.loads(selector.read_text())
    selection['enabled'] = enabled
    _publish_selection(layout, plugin_id, selection)
    return {'id': plugin_id, 'enabled': enabled}


def _collect_adapter_pins(node, versions_root: Path, referenced: set[tuple[str, str]], keep_all_ids: set[str],
                          *, transport=None) -> None:
    if isinstance(node, dict):
        # Platforms own the transport, while persisted Job routes store it
        # alongside handler. SSH argv belongs to the remote filesystem.
        if node.get('transport') in ('local', 'ssh'):
            transport = node['transport']
        # Older local configurations point directly into .versions. These
        # handlers must survive upgrades even without a session or adapter_pin.
        handler = node.get('handler')
        if transport != 'ssh' and isinstance(handler, list):
            for arg in handler:
                if isinstance(arg, str) and Path(arg).is_absolute():
                    path = Path(os.path.normpath(arg))
                    # An installation can also be reached via a parent alias.
                    # Resolve the original argv so symlinks before ".." count.
                    if not path.is_relative_to(versions_root) or ".." in Path(arg).parts:
                        try:
                            path = Path(arg).resolve()
                        except (OSError, RuntimeError, ValueError) as error:
                            raise ValueError("cannot gc plugins while a handler path is unresolved") from error
                    if path.is_relative_to(versions_root):
                        parts = path.relative_to(versions_root).parts
                        if len(parts) >= 2:
                            referenced.add((parts[0], parts[1]))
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
            _collect_adapter_pins(val, versions_root, referenced, keep_all_ids, transport=transport)
    elif isinstance(node, list):
        for item in node:
            _collect_adapter_pins(item, versions_root, referenced, keep_all_ids, transport=transport)


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob('*'):
        try:
            if not item.is_symlink() and item.is_file():
                total += item.lstat().st_size
        except OSError:
            pass
    return total


def gc_plugins(install_root, *, dry_run: bool = False, config_file=None):
    """Remove unreferenced immutable plugin revisions under plugins/.versions/.

    Retains every revision referenced by:
    - active or disabled plugin selectors (plugins/*.json),
    - persisted session bindings (sessions/*/*/extensions.json),
    - managed resource pins (state/installation/resources.json),
    - local handlers in source and generated execution configuration,
    - recorded workspace job adapter pins and legacy handler paths.

    Abort before deletion if the generated Job configuration is unsafe or unreadable.
    """
    layout = app_paths(install_root, config_file=config_file)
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

    # Explicit handlers can be in either the source config or the last
    # generated execution config, including during a pending reconfiguration.
    _collect_adapter_pins(layout.effective_execution(), versions_root, referenced, keep_all_ids)
    import tomllib
    try:
        job_config = physical_path(layout.job_config, label="generated job config", regular_file=True)
        if job_config.exists():
            with job_config.open('rb') as stream:
                generated = tomllib.load(stream)
            _collect_adapter_pins(generated, versions_root, referenced, keep_all_ids)
    except (OSError, ValueError) as error:
        raise ValueError(f'cannot gc plugins while generated job config is invalid: {layout.job_config}') from error

    # 4. Recorded job adapter pins across workspaces (operations/jobs/*.json).
    #    Fail closed on unreadable/corrupt records so GC never removes pinned
    #    revisions needed to poll or collect active Jobs.
    if layout.workspace_root.is_dir():
        for job_file in sorted(layout.workspace_root.glob('*/operations/jobs/*.json')):
            if job_file.is_symlink() or not job_file.is_file():
                raise ValueError(f'cannot gc plugins while workspace job record is invalid: {job_file}')
            try:
                record = json.loads(job_file.read_text(encoding='utf-8'))
            except (OSError, ValueError) as error:
                raise ValueError(f'cannot gc plugins while workspace job record is unreadable: {job_file}') from error
            if not isinstance(record, dict):
                raise ValueError(f'cannot gc plugins while workspace job record is corrupt: {job_file}')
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


def list_plugins(install_root, *, config_file=None):
    layout = app_paths(install_root, config_file=config_file)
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
    run.add_argument('--config')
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
            cmd.add_argument('--release-url', help='Base URL serving coragent-plugins-manifest.json and verified archives.')
            cmd.add_argument('--release-version', help='Official release version tag to fetch from GitHub Releases.')
            cmd.add_argument('--expected-sha256', help='Expected SHA-256 digest of the plugin archive.')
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


def _plugin_run_env(layout, selected, declaration, *, package_root: Path, using_managed_python: bool) -> dict[str, str]:
    from research_agent.foundation.plugins import resolve_plugin_env_additions

    env = {key: value for key, value in os.environ.items() if not _is_scrubbed_run_env(key)}
    if using_managed_python:
        env.pop('PYTHONPATH', None)
    config_dir = layout.generated / 'plugins' / selected['id']
    env.update({
        'CORAGENT_INSTALL_ROOT': str(layout.root),
        'CORAGENT_PLUGIN_ROOT': str(selected['root']),
        'CORAGENT_PACKAGE_ROOT': str(package_root),
        'CORAGENT_PLUGIN_CONFIG_ROOT': str(layout.generated / 'plugins'),
        'CORAGENT_PLUGIN_CONFIG_DIR': str(config_dir),
        'CORAGENT_PLUGIN_DATA_ROOT': str(layout.state / 'plugins'),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONNOUSERSITE': '1',
    })
    env.update(resolve_plugin_env_additions(selected, declaration, selected['id'], config_dir=config_dir))
    return env


def main(argv=None):
    args = parse_args(argv)
    if args.action == 'pack':
        packed = pack_plugin(args.source, args.output)
        print(json.dumps({'id': packed['id'], 'digest': packed['digest'], 'archive': packed['archive']}))
        return 0
    config_file = getattr(args, 'config', None)
    layout = app_paths(args.install_root, config_file=config_file)
    if args.action == 'run':
        selected = next((p for p in discover_plugins(install_root=layout.root, strict=False) if p['id'] == args.plugin), None)
        if selected is None or args.command not in selected['commands']:
            raise ValueError('plugin command is not enabled')
        from research_agent.foundation.plugins import expand_plugin_command
        declaration = selected['commands'][args.command]
        python, using_managed = _managed_python(layout)
        package_root = _active_package_root(layout)
        command = expand_plugin_command(declaration['command'], selected['root'], python_executable=python)
        arguments = args.arguments[1:] if args.arguments[:1] == ['--'] else args.arguments
        process = subprocess.Popen(
            [*command, *arguments],
            start_new_session=True,
            env=_plugin_run_env(layout, selected, declaration, package_root=package_root, using_managed_python=using_managed),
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
        print(json.dumps({'install_root': str(layout.root), 'plugins': list_plugins(layout.root, config_file=config_file)}, indent=2))
        return 0
    if args.action == 'gc':
        if args.dry_run:
            result = gc_plugins(layout.root, dry_run=True, config_file=config_file)
        else:
            with _configuration.locked_publication(layout.root):
                result = gc_plugins(layout.root, dry_run=False, config_file=config_file)
        print(json.dumps(result, indent=2))
        return 0
    if args.dry_run:
        result = {'action': args.action, 'plugin': args.plugin, 'dry_run': True}
        if args.action == 'install':
            source, temporary = resolve_plugin_source(
                args.plugin,
                source_root=args.source_root,
                release_url=args.release_url,
                release_version=args.release_version,
                expected_sha256=args.expected_sha256,
            )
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
            result = install_plugin(
                layout.root,
                args.plugin,
                source_root=args.source_root,
                release_url=args.release_url,
                release_version=args.release_version,
                expected_sha256=args.expected_sha256,
                config_file=config_file,
            )
        elif args.action == 'remove':
            result = remove_plugin(layout.root, args.plugin, config_file=config_file)
        else:
            result = set_enabled(layout.root, args.plugin, args.action == 'enable', config_file=config_file)
    print(json.dumps({'ok': True, **result}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
