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

SCHEMA = 'coragent-installation/3'


def parse_execution_dropin(raw, source):
    """Normalize a standalone compute-environment plugin TOML into an execution fragment."""
    if not isinstance(raw, dict):
        raise ValueError(f'execution drop-in {source} must be a TOML table')
    if 'execution' in raw:
        extra = set(raw) - {'execution'}
        if extra:
            raise ValueError(f'execution drop-in {source} has unsupported top-level sections: {sorted(extra)}')
        body = raw['execution']
        if not isinstance(body, dict):
            raise ValueError(f'execution drop-in {source} [execution] must be a table')
    else:
        extra = set(raw) - {'schema_version', 'default_platform', 'platforms'}
        if extra:
            raise ValueError(f'execution drop-in {source} has unsupported top-level keys: {sorted(extra)}')
        body = raw
    schema_version = body.get('schema_version', 2)
    if schema_version != 2:
        raise ValueError(f'execution drop-in {source} requires schema_version = 2')
    platforms = body.get('platforms')
    if not isinstance(platforms, dict) or not platforms:
        raise ValueError(f'execution drop-in {source} must declare at least one platform under [platforms.*] or [execution.platforms.*]')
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
        merged = copy.deepcopy(base_execution)
    else:
        merged = {'schema_version': 2, 'platforms': {}}
    merged.setdefault('schema_version', 2)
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
    def __init__(self, root=None, *, config_file=None):
        selected = config_file or os.environ.get('CORAGENT_CONFIG')
        if root is None:
            initial = selected or Path.home() / 'soft/coragent/config/config.toml'
            # Discover existing split installations without changing their ownership.
            legacy = Path.home() / '.config/coragent/config.toml'
            if not selected and not Path(initial).exists() and legacy.exists():
                initial = legacy
                selected = str(legacy)
            root = Configuration(initial).read(required=False).get('paths', {}).get('software_root')
        self.root = _dedicated(root or Path.home() / 'soft/coragent', 'software root')
        for name in ('config', 'state', 'generated', 'jobs', 'backups', 'packs'):
            if (self.root / name).is_symlink():
                raise ValueError(f'installation directory cannot be a symlink: {self.root / name}')
        self.locator = self.root / 'installation.json'
        locator = {}
        if self.locator.exists():
            if self.locator.is_symlink(): raise ValueError('installation locator cannot be a symlink')
            locator = json.loads(self.locator.read_text())
            if locator.get('schema_version') != SCHEMA or locator.get('install_root') != str(self.root):
                raise ValueError('unsupported installation layout; a fresh installation is required')
            if selected and str(Path(selected).expanduser().resolve()) != locator.get('config_file'):
                raise ValueError('configuration does not match installation ownership record')
            selected = locator['config_file']
        config_path = Path(selected or self.root / 'config/config.toml').expanduser().absolute()
        self.config_file = config_path.parent.resolve() / config_path.name
        self.configuration = Configuration(self.config_file)
        document = self.configuration.read(required=bool(locator))
        configured = document.get('paths', {})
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
    def packs(self): return self.root / 'packs'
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
    def email_config(self): return self.generated / 'email.toml'
    @property
    def resolver_config(self): return self.generated / 'name-resolver.toml'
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
        if self.marker.is_file() and not self.marker.is_symlink():
            try:
                recorded = json.loads(self.marker.read_text(encoding='utf-8')).get('installation_id')
                if isinstance(recorded, str) and recorded.strip():
                    return recorded.strip()
            except (OSError, ValueError):
                pass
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
        configured = self.configuration.read(required=False).get('runtime', {}).get('env_root')
        value = _dedicated(configured or os.environ.get('CORAGENT_HOST_ENV_ROOT', self.root / 'host-envs'), 'Host environment store')
        if value == self.root or self.root.is_relative_to(value):
            raise ValueError('Host environment store must be a dedicated directory')
        for protected in (self.config, self.state, self.generated, self.jobs, self.backups, self.packs, self.workspace_root):
            if value == protected or value.is_relative_to(protected) or protected.is_relative_to(value):
                raise ValueError('Host environment store must be separate from configuration, state and workspaces')
        return value

    def initialize(self):
        if any((self.root / name).exists() or (self.root / name).is_symlink() for name in ('.pi', '.agents', 'etc', 'var')):
            raise ValueError('old installation layout is unsupported; use a fresh installation directory')
        shared_parents = {Path('/'), Path.home().resolve(), Path('/tmp').resolve(), Path('/etc').resolve(), (Path.home() / '.config').resolve()}
        for directory in (self.root, self.config, self.state, self.state/'installation', self.runtime_home,
                          self.host_state, self.sessions, self.log, self.cache, self.pi_runtime, self.pi_config,
                          self.generated/'secrets', self.jobs, self.backups):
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

    def materialize(self, *, strict=False):
        """Build disposable inputs from the operator document in one direction.

        Optional component errors do not prevent reading the research workspace.
        Installation uses strict mode before activation; runtime diagnostics keep
        the component error explicit without retaining an obsolete projection.
        """
        from research_agent.integrations.email_config import project_notification_config
        document = self.configuration.read()
        # Environment passwords belong to the caller or service environment;
        # a previous generated capture must never become a second secret source.
        projections = {self.generated / 'secrets/service.env': None}
        status = {}
        secret_path = self.generated / 'secrets/smtp-password'
        for component, section, target in (
                ('execution', 'execution', self.job_config),
                ('email', 'notifications', self.email_config)):
            if component != 'execution' and section not in document:
                projections[target] = None
                status[component] = {'state': 'not_configured'}
                if component == 'email':
                    projections[secret_path] = None
                continue
            try:
                dropin_names = []
                if component == 'execution':
                    dropins = load_execution_dropins(self.execution_dir)
                    if section not in document and not dropins:
                        projections[target] = None
                        status[component] = {'state': 'not_configured'}
                        continue
                    dropin_names = [name for name, _ in dropins]
                    raw = merge_execution_config(document.get(section), dropins)
                else:
                    raw = document[section]
                if component == 'email':
                    # Disabled email never reads a password reference.
                    from research_agent.integrations.email_config import parse_notification_config
                    parsed = parse_notification_config({'notifications': raw}, base_dir=self.config)
                    resolved = self.configuration.resolve_credentials({'email': parsed})
                    value, password = project_notification_config({'notifications': resolved}, password_path=secret_path)
                    projections[secret_path] = password + '\n' if password is not None else None
                    state = 'configured' if parsed['enabled'] else 'disabled'
                else:
                    resolved = self.configuration.resolve_credentials(raw)
                    value = {'execution': resolved}
                    from research_agent.jobs.config_contract import validate_job_config
                    validate_job_config(value)
                    state = 'configured'
                projections[target] = toml_text(value)
                status[component] = {'state': state, **({'dropins': dropin_names} if dropin_names else {})}
            except ValueError as error:
                if strict:
                    raise ValueError(f'{component} configuration is invalid: {error}') from error
                projections[target] = None
                if component == 'email':
                    projections[secret_path] = None
                status[component] = {'state': 'invalid',
                    'error': f'{component} configuration is invalid; check config.toml and its credential references'}
        # Project optional Domain Pack config_sections generically without hardcoding domain schemas in Core.
        # Only integrity-verified packs installed under this root (or an explicit CORAGENT_PACK_DIRS) count.
        from research_agent.foundation.packs import discover_pack_config_sections, validate_pack_config_section
        pack_sections = discover_pack_config_sections(install_root=self.root)
        installed_pack_ids = {spec['pack_id'] for spec in pack_sections.values()}
        packs_doc = document.get('packs', {})
        for pack_id in sorted(set(packs_doc) - installed_pack_ids):
            status[f'packs.{pack_id}'] = {
                'state': 'invalid', 'pack_id': pack_id,
                'error': f'[packs.{pack_id}] is configured but Domain Pack {pack_id!r} is not installed',
            }
            if strict:
                raise ValueError(status[f'packs.{pack_id}']['error'])
        if 'name_resolver' in document and 'name_resolver' not in pack_sections:
            status['name_resolver'] = {
                'state': 'invalid',
                'error': 'name_resolver is configured but no installed Domain Pack declares it',
            }
            if strict:
                raise ValueError(status['name_resolver']['error'])
        if 'name_resolver' not in pack_sections:
            projections[self.resolver_config] = None
        stale_pack_dirs = []
        if (self.generated / 'packs').is_dir():
            stale_pack_dirs = [path for path in (self.generated / 'packs').iterdir() if path.name not in installed_pack_ids]
        for section_name, spec in pack_sections.items():
            pack_id = spec['pack_id']
            pack_target = self.generated / 'packs' / pack_id / spec['generated_filename']
            legacy_target = self.generated / spec['generated_filename']
            pack_table = packs_doc.get(pack_id, {})
            has_pack_raw = section_name in pack_table
            has_top_raw = section_name in document
            if not has_pack_raw and not has_top_raw:
                projections[pack_target] = None
                if legacy_target.exists():
                    projections[legacy_target] = None
                status[section_name] = {'state': 'not_configured', 'pack_id': pack_id}
                continue
            try:
                raw = pack_table[section_name] if has_pack_raw else document[section_name]
                resolved = self.configuration.resolve_credentials(raw)
                validate_pack_config_section(section_name, resolved, spec=spec)
                rendered = toml_text(resolved)
                projections[pack_target] = rendered
                if has_top_raw:
                    projections[legacy_target] = rendered
                elif legacy_target.exists():
                    projections[legacy_target] = None
                status[section_name] = {'state': 'configured', 'pack_id': pack_id}
            except ValueError as error:
                if strict:
                    raise ValueError(f'{section_name} configuration is invalid: {error}') from error
                projections[pack_target] = None
                projections[legacy_target] = None
                status[section_name] = {
                    'state': 'invalid',
                    'pack_id': pack_id,
                    'error': f'{section_name} configuration is invalid; check config.toml and its credential references',
                }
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
        # Generated config of removed Domain Packs may contain resolved secrets.
        for path in stale_pack_dirs:
            if path.is_symlink() or not path.is_dir():
                path.unlink()
            else:
                shutil.rmtree(path)
        atomic_write(self.generated / 'configuration-status.json', json.dumps(status, indent=2) + '\n')
        return self


def paths(root=None, *, config_file=None): return AppLayout(root, config_file=config_file)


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
