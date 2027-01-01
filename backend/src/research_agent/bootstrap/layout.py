"""Canonical software, configuration, local state and workspace layout."""
from __future__ import annotations
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import tomllib
import uuid
from research_agent.configuration.configuration import Configuration, atomic_write, toml_text
from research_agent.foundation.path_safety import physical_path

SCHEMA = 'coragent-installation/3'


def parse_execution_dropin(raw, source):
    """Validate a standalone compute-environment drop-in TOML under `[execution]`."""
    if not isinstance(raw, dict):
        raise ValueError(f'execution drop-in {source} must be a TOML table')
    if set(raw) != {'execution'}:
        raise ValueError(f'execution drop-in {source} must declare only a top-level [execution] table')
    body = raw['execution']
    if not isinstance(body, dict):
        raise ValueError(f'execution drop-in {source} [execution] must be a table')
    extra = set(body) - {'schema_version', 'default_platform', 'platforms'}
    if extra:
        raise ValueError(f'execution drop-in {source} has unsupported [execution] keys: {sorted(extra)}')
    schema_version = body.get('schema_version')
    if schema_version != 2:
        raise ValueError(f'execution drop-in {source} requires [execution] schema_version = 2')
    platforms = body.get('platforms')
    if not isinstance(platforms, dict) or not platforms:
        raise ValueError(f'execution drop-in {source} must declare at least one platform under [execution.platforms.*]')
    fragment = {'schema_version': 2, 'platforms': copy.deepcopy(platforms)}
    if 'default_platform' in body:
        fragment['default_platform'] = body['default_platform']
    return fragment


def load_execution_dropins(directory: Path):
    """Load drop-in compute-environment TOML files from `<config>/execution.d/`."""
    if not directory.exists():
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f'execution drop-in directory is invalid: {directory}')
    loaded = []
    for item in sorted(directory.iterdir(), key=lambda p: p.name):
        if item.suffix != '.toml':
            continue
        if item.is_symlink() or not item.is_file():
            raise ValueError(f'execution drop-in must be a regular file: {item}')
        try:
            with item.open('rb') as handle:
                raw = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f'execution drop-in {item.name} is unreadable: {exc}') from exc
        loaded.append((item.name, parse_execution_dropin(raw, item.name)))
    return loaded


def merge_execution_config(base_execution, dropins):
    """Merge config.toml `[execution]` with pluggable `execution.d/*.toml` fragments."""
    if base_execution is None and not dropins:
        return None
    if base_execution is not None:
        if not isinstance(base_execution, dict):
            raise ValueError('execution section must be a table')
        if base_execution.get('schema_version') != 2:
            raise ValueError('execution.schema_version must be 2')
        merged = copy.deepcopy(base_execution)
    else:
        merged = {'schema_version': 2, 'platforms': {}}
    platforms = dict(merged.get('platforms') or {})
    default_platform = merged.get('default_platform')
    default_source = 'config.toml' if default_platform else None
    for filename, fragment in dropins:
        for name, body in fragment['platforms'].items():
            if name in platforms:
                raise ValueError(f'duplicate execution platform {name!r} in {filename}')
            platforms[name] = copy.deepcopy(body)
        if fragment.get('default_platform'):
            candidate_default = fragment['default_platform']
            if default_platform and default_platform != candidate_default:
                raise ValueError(
                    f'conflicting default_platform {candidate_default!r} in {filename} '
                    f'(already set to {default_platform!r} by {default_source})'
                )
            default_platform = candidate_default
            default_source = filename
    merged['platforms'] = platforms
    if default_platform:
        merged['default_platform'] = default_platform
    elif len(platforms) == 1:
        merged['default_platform'] = next(iter(platforms))
    elif len(platforms) > 1:
        raise ValueError(
            'execution configuration with multiple platforms requires an explicit default_platform '
            'in config.toml or an execution.d/*.toml file'
        )
    return merged


def _dedicated(value, label):
    path = Path(value).expanduser()
    if not path.is_absolute(): raise ValueError(f'{label} must be absolute')
    resolved = path.resolve()
    if resolved in {Path('/'), Path.home().resolve(), Path.home().resolve().parent}:
        raise ValueError(f'{label} must be a dedicated directory')
    return resolved


class AppLayout:
    def __init__(self, root=None, *, config_file=None, allow_moved: bool = False):
        selected = config_file or os.environ.get('CORAGENT_CONFIG')
        if root is None:
            initial = selected or Path.home() / 'soft/coragent/config/config.toml'
            root = Configuration(initial).read(required=False).get('paths', {}).get('software_root')
        self.root = _dedicated(root or Path.home() / 'soft/coragent', 'software root')
        for name in ('config', 'state', 'generated', 'jobs', 'backups', 'plugins'):
            if (self.root / name).is_symlink():
                raise ValueError(f'installation directory cannot be a symlink: {self.root / name}')
        self.locator = self.root / 'installation.json'
        self._moved_from: Path | None = None
        locator = {}
        if self.locator.exists():
            if self.locator.is_symlink(): raise ValueError('installation locator cannot be a symlink')
            locator = json.loads(self.locator.read_text())
            if locator.get('schema_version') != SCHEMA:
                raise ValueError('unsupported installation layout; a fresh installation is required')
            if locator.get('install_root') != str(self.root):
                if not allow_moved or not isinstance(locator.get('install_root'), str) or not locator.get('install_root'):
                    raise ValueError('unsupported installation layout; a fresh installation is required')
                old_prefix = locator['install_root'].rstrip('/') or '/'
                new_prefix = str(self.root).rstrip('/') or '/'
                self._moved_from = Path(old_prefix)
                for key in ('config_file', 'state_root'):
                    val = locator.get(key)
                    if isinstance(val, str) and (val == old_prefix or val.startswith(old_prefix + '/')):
                        locator[key] = new_prefix + val[len(old_prefix):]
            if selected and str(Path(selected).expanduser().resolve()) != locator.get('config_file'):
                raise ValueError('configuration does not match installation ownership record')
            selected = locator['config_file']
        config_path = Path(selected or self.root / 'config/config.toml').expanduser().absolute()
        self.config_file = config_path.parent.resolve() / config_path.name
        self.configuration = Configuration(self.config_file)
        document = self.configuration.read(required=bool(locator))
        configured = dict(document.get('paths', {}))
        if self._moved_from is not None:
            old_prefix = str(self._moved_from).rstrip('/') or '/'
            new_prefix = str(self.root).rstrip('/') or '/'
            for key in ('software_root', 'state_root'):
                val = configured.get(key)
                if isinstance(val, str) and (val == old_prefix or val.startswith(old_prefix + '/')):
                    configured[key] = new_prefix + val[len(old_prefix):]
        if root is None and configured.get('software_root'):
            self.root = _dedicated(configured['software_root'], 'software root')
            self.locator = self.root / 'installation.json'
        if configured.get('software_root') and _dedicated(configured['software_root'], 'software root') != self.root:
            raise ValueError('configuration software_root does not match installation')
        self._state = _dedicated(configured.get('state_root', self.root / 'state'), 'state root')
        self.workspace_root = _dedicated(configured.get('workspace_root', Path.home() / 'DATA/coragent/workspaces'), 'workspace root')
        roots = (self.root, self.config, self.state, self.workspace_root)
        for i, left in enumerate(roots):
            for right in roots[i+1:]:
                if left == self.root and right in (self.root / 'config', self.root / 'state'):
                    continue
                if left == right or left.is_relative_to(right) or right.is_relative_to(left):
                    raise ValueError('software, configuration, state and workspace roots must be separate dedicated directories')
        if locator and locator.get('state_root') != str(self.state):
            raise ValueError('state_root differs from installation ownership record; reinstall explicitly')

    @property
    def config(self): return self.config_file.parent.resolve()
    @property
    def execution_dir(self): return self.config / 'execution.d'
    @property
    def marker(self): return self.state / 'installation/installation.json'
    @property
    def releases(self): return self.root / 'releases'
    @property
    def current(self): return self.root / 'current'
    @property
    def plugins(self): return self.root / 'plugins'
    @property
    def state(self): return self._state
    @property
    def generated(self): return self.data_root / 'generated'
    @property
    def data_root(self):
        # Preserve explicitly configured split layouts until an offline migration.
        return self.root if self.state == self.root / 'state' else self.state
    @property
    def jobs(self): return self.data_root / 'jobs'
    @property
    def backups(self): return self.data_root / 'backups'
    @property
    def install_state(self): return self.state / 'installation/install-state.json'
    @property
    def runtime_home(self): return self.state / 'installation/python'
    @property
    def host_state(self): return self.state / 'host'
    @property
    def sessions(self): return self.state / 'pi/sessions'
    @property
    def log(self): return self.state / 'logs'
    @property
    def cache(self): return self.state / 'cache'
    @property
    def pi_runtime(self): return self.root / 'runtimes/pi'
    @property
    def pi_config(self): return self.state / 'pi/agent'
    @property
    def job_config(self): return self.generated / 'job.toml'
    @property
    def remote_config(self): return self.generated / 'remote-host.json'
    @property
    def credentials(self): return self.configuration.credentials_path
    @property
    def guards(self):
        service = self.read_config().get('service') or {}
        runtime_dir = (os.environ.get('XDG_RUNTIME_DIR') or '').strip() or f'/run/user/{os.getuid()}'
        base = service.get('runtime_dir') or str(Path(runtime_dir) / 'coragent')
        return Path(base) / self.identity / 'guards'
    @property
    def identity(self):
        if self.marker.exists() or self.marker.is_symlink():
            if self.marker.is_symlink() or not self.marker.is_file():
                raise ValueError('installation record must be a regular file')
            document = json.loads(self.marker.read_text(encoding='utf-8'))
            recorded = document.get('installation_id') if isinstance(document, dict) else None
            if not isinstance(recorded, str) or not recorded.strip():
                raise ValueError('installation record is missing installation_id')
            return recorded.strip()
        return hashlib.sha256(os.fsencode(self.root)).hexdigest()[:16]

    def effective_execution(self, *, resolve_credentials=False):
        """Return the merged `[execution]` table from config.toml and execution.d/*.toml."""
        document = self.configuration.read(required=False)
        dropins = load_execution_dropins(self.execution_dir)
        merged = merge_execution_config(document.get('execution'), dropins)
        if merged is None:
            return None
        return self.configuration.resolve_credentials(merged) if resolve_credentials else merged

    def read_config(self):
        if self.marker.exists():
            if self.marker.is_symlink(): raise ValueError('installation record cannot be a symbolic link')
            value = json.loads(self.marker.read_text())
            if value.get('schema_version') != SCHEMA or value.get('install_root') != str(self.root):
                raise ValueError('unsupported or mismatched installation layout')
        else: value = {}
        document = self.configuration.read(required=False)
        value['workspace_root'] = str(self.workspace_root)
        value.pop('service', None)
        if 'service' in document: value['service'] = document['service']
        return value

    def update_config(self, **fields):
        self.initialize()
        value = self.read_config()
        if 'service' in fields:
            service = self.configuration.read().get('service', {})
            self.configuration.update(service={**service, **fields['service']})
        if 'workspace_root' in fields:
            doc = self.configuration.read()
            doc.setdefault('paths', {})['workspace_root'] = fields['workspace_root']
            self.configuration.write(doc)
        value.update(fields)
        atomic_write(self.marker, json.dumps(value, indent=2)+'\n')
        return self.marker

    @property
    def env_root(self):
        return self.resolve_env_root()

    def resolve_env_root(self, *, require_physical=False):
        configured = self.configuration.read(required=False).get('runtime', {}).get('env_root')
        source = configured or os.environ.get('CORAGENT_HOST_ENV_ROOT', self.root / 'host-envs')
        # GC needs the original path before _dedicated resolves any links.
        checked = physical_path(source, directory=True) if require_physical else None
        value = _dedicated(source, 'Host environment store')
        if checked is not None and checked != value:
            raise ValueError('Host environment store resolves outside the checked path')
        if value == self.root or self.root.is_relative_to(value):
            raise ValueError('Host environment store must be a dedicated directory')
        for protected in (self.config, self.state, self.generated, self.jobs, self.backups, self.plugins, self.workspace_root):
            if value == protected or value.is_relative_to(protected) or protected.is_relative_to(value):
                raise ValueError('Host environment store must be separate from configuration, state and workspaces')
        return value

    def initialize(self):
        if any((self.root / name).exists() or (self.root / name).is_symlink() for name in ('.pi', '.agents', 'etc', 'var')):
            raise ValueError('old installation layout is unsupported; use a fresh installation directory')
        shared_parents = {Path('/'), Path.home().resolve(), Path('/tmp').resolve(), Path('/etc').resolve(), (Path.home() / '.config').resolve()}
        for directory in (self.root, self.config, self.state, self.state/'installation', self.runtime_home,
                          self.host_state, self.sessions, self.log, self.cache, self.pi_runtime, self.pi_config,
                          self.generated/'secrets', self.jobs, self.backups, self.plugins):
            anchor = next(base for base in (self.root, self.config, self.state) if directory.is_relative_to(base))
            current = anchor
            for part in ('', *directory.relative_to(anchor).parts):
                current = current / part
                if current.is_symlink(): raise ValueError(f'installation directory cannot be a symlink: {current}')
                current.mkdir(mode=0o700, parents=True, exist_ok=True)
                if current.resolve() not in shared_parents:
                    current.chmod(0o700)
        document = self.configuration.read(required=False)
        document['paths'] = {'software_root': str(self.root), 'state_root': str(self.state), 'workspace_root': str(self.workspace_root)}
        self.configuration.write(document)
        locator = {'schema_version': SCHEMA, 'install_root': str(self.root), 'config_file': str(self.config_file), 'state_root': str(self.state)}
        atomic_write(self.locator, json.dumps(locator, indent=2)+'\n')
        if not self.marker.exists():
            atomic_write(self.marker, json.dumps({**locator, 'installation_id': uuid.uuid4().hex[:16], 'env_root': str(self.env_root), 'workspace_root': str(self.workspace_root)}, indent=2)+'\n')
        if not self.credentials.exists(): atomic_write(self.credentials, '{"models": {}, "secrets": {}}\n')
        return self

    def materialize(self, *, strict=False, plugin_strict=False):
        """Build disposable inputs from the operator document in one direction.

        Optional component errors do not prevent reading the research workspace.
        Installation uses strict mode before activation; runtime diagnostics keep
        the component error explicit without retaining an obsolete projection.
        """
        document = self.configuration.read()
        projections, status = {}, {}
        try:
            dropins = load_execution_dropins(self.execution_dir)
            effective = merge_execution_config(document.get('execution'), dropins)
            if effective is None:
                projections[self.job_config] = None
                status['execution'] = {'state': 'not_configured'}
            else:
                from research_agent.jobs.config_contract import validate_job_config
                value = {'execution': self.configuration.resolve_credentials(effective)}
                validate_job_config(value)
                projections[self.job_config] = toml_text(value)
                status['execution'] = {'state': 'configured', 'dropins': [name for name, _ in dropins]}
        except ValueError:
            if strict:
                raise
            projections[self.job_config] = None
            status['execution'] = {'state': 'invalid', 'error': 'Execution configuration is invalid'}
        # Every plugin owns a separate configuration namespace and output tree.
        from research_agent.foundation.plugins import discover_plugins, validate_plugin_config_section
        plugin_diagnostics = []
        plugins = discover_plugins(install_root=self.root, strict=plugin_strict, diagnostics=plugin_diagnostics)
        installed_plugin_ids = {plugin['id'] for plugin in plugins}
        plugins_doc = document.get('plugins', {})
        expected_files = set()
        for diagnostic in plugin_diagnostics:
            status['plugins.' + diagnostic['id']] = diagnostic
        for plugin_id in sorted(set(plugins_doc) - installed_plugin_ids):
            status['plugins.' + plugin_id] = {'state': 'unavailable', 'plugin_id': plugin_id}
        for plugin in plugins:
            plugin_id = plugin['id']
            configured = plugins_doc.get(plugin_id, {})
            unknown = set(configured) - plugin['config_sections'].keys()
            if unknown:
                if strict or plugin_strict:
                    raise ValueError(f'unknown configuration sections for plugin {plugin_id}: {sorted(unknown)}')
                status['plugins.' + plugin_id] = {'state': 'invalid', 'plugin_id': plugin_id}
            for section_name, spec in plugin['config_sections'].items():
                target = self.generated / 'plugins' / plugin_id / spec['generated_filename']
                expected_files.add(target)
                key = f'plugins.{plugin_id}.{section_name}'
                projections[target] = None
                if section_name not in configured:
                    status[key] = {'state': 'not_configured', 'plugin_id': plugin_id}
                    continue
                try:
                    resolved = self.configuration.resolve_credentials(configured[section_name])
                    validate_plugin_config_section(section_name, resolved, spec=spec)
                    projections[target] = toml_text(resolved)
                    status[key] = {'state': 'configured', 'plugin_id': plugin_id}
                except (OSError, ValueError, TypeError, KeyError) as error:
                    if strict or plugin_strict:
                        raise ValueError(f'plugin {plugin_id} configuration is invalid: {section_name}') from error
                    status[key] = {'state': 'invalid', 'plugin_id': plugin_id,
                                   'error': 'Plugin configuration validation failed'}
        # Remove obsolete sections as well as removed plugins; no global aliases.
        plugin_generated = self.generated / 'plugins'
        if plugin_generated.is_symlink():
            raise ValueError('plugin generated directory cannot be a symlink')
        if plugin_generated.is_dir():
            for path in plugin_generated.rglob('*'):
                if path.is_symlink():
                    raise ValueError('plugin generated configuration cannot contain symlinks')
                if path.is_file() and path not in expected_files:
                    projections[path] = None
        # Core model configuration remains a startup requirement when present.
        models = document.get('models')
        if models is not None:
            pi_models = {k: v for k, v in models.items() if k not in {'default_provider', 'default_model', 'default_thinking_level'}}
            projections[self.pi_config / 'models.json'] = (
                json.dumps(self.configuration.resolve_credentials(pi_models), indent=2) + '\n'
            )
        else:
            projections[self.pi_config / 'models.json'] = None
        # Project declarative default model & proxy preferences into Pi settings.json when configured.
        settings_updates = {}
        if isinstance(models, dict):
            if isinstance(models.get('default_provider'), str) and models['default_provider'].strip():
                settings_updates['defaultProvider'] = models['default_provider'].strip()
            if isinstance(models.get('default_model'), str) and models['default_model'].strip():
                settings_updates['defaultModel'] = models['default_model'].strip()
            if isinstance(models.get('default_thinking_level'), str) and models['default_thinking_level'].strip():
                settings_updates['defaultThinkingLevel'] = models['default_thinking_level'].strip()
        runtime_section = document.get('runtime')
        if isinstance(runtime_section, dict) and isinstance(runtime_section.get('http_proxy'), str) and runtime_section['http_proxy'].strip():
            settings_updates['httpProxy'] = runtime_section['http_proxy'].strip()
        if settings_updates:
            settings_path = self.pi_config / 'settings.json'
            existing_settings = {}
            if settings_path.is_file() and not settings_path.is_symlink():
                try:
                    loaded = json.loads(settings_path.read_text(encoding='utf-8'))
                except (OSError, ValueError) as exc:
                    raise ValueError(f'Pi settings file is corrupt or unreadable ({settings_path}): {exc}') from exc
                if not isinstance(loaded, dict):
                    raise ValueError(f'Pi settings file must be a JSON object ({settings_path})')
                existing_settings = loaded
            existing_settings.update(settings_updates)
            projections[settings_path] = json.dumps(existing_settings, indent=2) + '\n'
        remote = document.get('remote_host')
        projections[self.remote_config] = json.dumps(remote, indent=2) + '\n' if remote is not None else None
        web_token = self.configuration.credentials().get('secrets', {}).get('web_token')
        projections[self.generated / 'web/auth.token'] = web_token + '\n' if web_token else None
        for target, content in projections.items():
            if content is None:
                target.unlink(missing_ok=True)
            else:
                atomic_write(target, content)
        if plugin_generated.is_dir():
            for directory in sorted(plugin_generated.rglob('*'), reverse=True):
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
        atomic_write(self.generated / 'configuration-status.json', json.dumps(status, indent=2) + '\n')
        return self


def paths(root=None, *, config_file=None, allow_moved: bool = False):
    return AppLayout(root, config_file=config_file, allow_moved=allow_moved)


def _detect_network_filesystem(path: Path) -> str | None:
    """Detect whether path resides on NFS/Lustre/GPFS where SQLite WAL locking is unsafe."""
    mounts = Path('/proc/mounts')
    if not mounts.is_file():
        return None
    target = str(path.resolve())
    best_mount, best_fs = '', None
    try:
        for line in mounts.read_text(encoding='utf-8').splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mount_point, fs_type = parts[1], parts[2].lower()
            if target == mount_point or target.startswith(mount_point.rstrip('/') + '/'):
                if len(mount_point) > len(best_mount):
                    best_mount, best_fs = mount_point, fs_type
    except OSError:
        return None
    if best_fs and (best_fs.startswith(('nfs', 'lustre', 'gpfs', 'ceph', 'cifs', 'smb', 'fuse.sshfs'))):
        return best_fs
    return None


def inspect_installation(root):
    findings=[]; warnings=[]; release=None; resolved_paths={}
    try:
        layout=paths(root)
        resolved_paths = {
            'software_root': str(layout.root),
            'config_file': str(layout.config_file),
            'credentials_file': str(layout.credentials),
            'state_root': str(layout.state),
            'data_root': str(layout.data_root),
            'workspace_root': str(layout.workspace_root),
            'generated': str(layout.generated),
            'jobs': str(layout.jobs),
            'backups': str(layout.backups),
            'sessions': str(layout.sessions),
            'pi_runtime': str(layout.pi_runtime),
            'pi_config': str(layout.pi_config),
            'env_root': str(layout.env_root),
        }
        net_fs = _detect_network_filesystem(layout.state)
        if net_fs:
            warnings.append({'code': 'state_on_network_fs',
                             'message': f'state_root resides on network filesystem ({net_fs}); move paths.state_root to node-local storage to protect SQLite WAL databases'})
        if not layout.marker.is_file(): raise ValueError('installation configuration is missing')
        layout.read_config()
        selected=layout.current.resolve(strict=True)
        if selected.parent != layout.releases: raise ValueError('current must select one direct release')
        release=selected.name
        state=json.loads(layout.install_state.read_text())
        if state.get('current_release_id')!=release or state.get('package_root')!=str(selected):
            raise ValueError('current and installation receipt disagree')
    except (OSError,ValueError,RuntimeError) as error: findings.append({'code':'invalid_layout','message':str(error)})
    return {'schema_version':SCHEMA,'root':str(root),'layout':'standalone','ok':not findings,
            'release_id':release,'paths':resolved_paths,'warnings':warnings,'findings':findings}
