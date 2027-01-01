#!/usr/bin/env python3
"""Verify that the operation/backend registry covers execution.json exactly once."""
from __future__ import annotations
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.bundled_plugins import bundled_plugins


def check_registry(skills: Path, registry: Path, catalogs: list[Path]) -> None:
    documents = [json.loads(path.read_text()) for path in catalogs]
    valid_skills = {p.name for p in skills.iterdir() if (p / 'SKILL.md').is_file()}
    expected = [
        (entry['id'], kind, entry['skill'] if kind == 'executor' else entry.get('skill'))
        for catalog in documents
        for group, kind in (('executors', 'executor'), ('validators', 'validator'), ('acceptance_profiles', 'profile'))
        for entry in catalog.get(group, [])
    ]
    rows = [line for line in registry.read_text().splitlines() if line.startswith('| `')]
    found = []
    for row in rows:
        match = re.match(r'^\| `([^`]+)` \| `([^`]+)` \| `([^`]+)` \|', row)
        if not match:
            raise SystemExit(f'invalid operation/backend registry row: {row}')
        skill = match.group(3)
        if skill not in valid_skills:
            raise SystemExit(f'operation/backend registry references unknown skill {skill!r}: {row}')
        found.append((match.group(1), match.group(2), skill))
    if len(found) != len(set(found)):
        raise SystemExit('operation/backend registry contains duplicate ID/type/skill records')
    expected_ids = sorted((item[0], item[1]) for item in expected)
    found_ids = sorted((item[0], item[1]) for item in found)
    if found_ids != expected_ids:
        raise SystemExit(f'operation/backend registry mismatch: missing={sorted(set(expected_ids)-set(found_ids))}, extra={sorted(set(found_ids)-set(expected_ids))}')
    expected_skills = {(item[0], item[1]): item[2] for item in expected if item[2] is not None}
    for rec_id, rec_type, skill in found:
        if (rec_id, rec_type) in expected_skills and expected_skills[(rec_id, rec_type)] != skill:
            raise SystemExit(f'operation/backend registry owner skill mismatch for {rec_id}: expected {expected_skills[(rec_id, rec_type)]!r}, got {skill!r}')
    print(f'operation/backend registry covers {len(found)} registered records')


def main() -> None:
    for manifest, catalogs in bundled_plugins(ROOT):
        skills = manifest.parent / 'skills'
        for registry in skills.glob('*/references/operation_backend_registry.md'):
            check_registry(skills, registry, catalogs)


if __name__ == '__main__':
    main()
