#!/usr/bin/env python3
"""Check every registered executor/validator/profile closure against the source tree."""
from __future__ import annotations
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.bundled_plugins import bundled_plugins

def digest(path: Path) -> str:
    return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()

def source(base: Path, rel: str) -> Path:
    path = base / rel
    if (not path.is_file() or path.is_symlink()
            or path.resolve() != path.absolute()
            or not path.resolve().is_relative_to(base)):
        raise SystemExit(f'missing or symlinked execution resource: {rel}')
    return path

def check_catalog(path: Path) -> int:
    catalog = json.loads(path.read_text())
    count = 0
    for entry in [*catalog['executors'], *catalog['validators']]:
        if entry.get('entry') is not None:
            source(path.parent, entry['entry'])
        for rel, expected in (entry.get('resources') or {}).items():
            if isinstance(expected, dict):
                rel, expected = expected['path'], expected['sha256']
            if digest(source(path.parent, rel)) != expected:
                raise SystemExit(f'changed resource: {entry["id"]}: {rel}')
        count += 1
    for profile in catalog.get('acceptance_profiles', []):
        for check in profile.get('checks', []):
            if not any(v['id'] == check['validator_id'] and str(v['version']) == str(check['validator_version']) for v in catalog['validators']):
                raise SystemExit(f'unresolved validator: {profile["id"]}: {check["validator_id"]}')
    return count


def main() -> None:
    count = sum(check_catalog(path) for _, paths in bundled_plugins(ROOT) for path in paths)
    print(f'execution closure covers {count} executors and validators; acceptance profiles resolve')

if __name__ == '__main__':
    main()
