"""Validate the exact official plugin archives supplied for release acceptance."""
import json
from pathlib import Path
import re

from research_agent.foundation.io import file_sha256_and_size

OFFICIAL_PLUGINS = {'batch-schedulers', 'chemical', 'email', 'qrun'}


def plugin_archives(manifest: Path, version: str):
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError('plugin release manifest must be a regular file')
    value = json.loads(manifest.read_text())
    if not isinstance(value, dict):
        raise ValueError('plugin release manifest must be a JSON object')
    plugins = value.get('plugins')
    if (value.get('schema_version') != 'coragent-plugins-release/1'
            or value.get('version') != version
            or not isinstance(plugins, dict)
            or set(plugins) != OFFICIAL_PLUGINS):
        raise ValueError('release requires all official plugins at the package version')
    result = {}
    for plugin_id, entry in plugins.items():
        if not isinstance(entry, dict):
            raise ValueError('invalid plugin release identity')
        name = entry.get('filename', '')
        if (entry.get('id') != plugin_id or entry.get('version') != version
                or not isinstance(name, str)
                or name != f'coragent-plugin-{plugin_id}-{version}.tar.gz'
                or Path(name).name != name
                or not isinstance(entry.get('digest'), str)
                or not re.fullmatch(r'sha256:[a-f0-9]{64}', entry['digest'])):
            raise ValueError('invalid plugin release identity')
        archive = manifest.parent / name
        if archive.is_symlink() or not archive.is_file():
            raise ValueError('plugin release archive bytes do not match manifest')
        digest, size = file_sha256_and_size(archive)
        if size != entry.get('size_bytes') or digest != entry.get('sha256'):
            raise ValueError('plugin release archive bytes do not match manifest')
        result[plugin_id] = {**entry, 'path': str(archive)}
    return result
