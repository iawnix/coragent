"""Collect file facts without interpreting domain results."""
from pathlib import Path
from research_agent.foundation.io import file_sha256_and_size
import os
import stat

from research_agent.foundation.path_safety import has_symlink_component, lexical_path


def _check_safe(root: Path, path: Path) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValueError('output escapes job cwd') from exc
    current = root
    for part in relative.parts:
        current = current / part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                raise ValueError('output path contains a symlink or escapes job cwd')
        except FileNotFoundError:
            break
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('output escapes job cwd')


def collect_outputs(root, declarations):
    root = lexical_path(root)
    rows = []
    errors = []
    for item in declarations:
        candidate = lexical_path(root / item['path'])
        _check_safe(root, candidate)
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            st = None
        if item.get('recursive') or (st is not None and stat.S_ISDIR(st.st_mode)):
            files = []
            if st is not None and stat.S_ISDIR(st.st_mode):
                for current, dirs, filenames in os.walk(candidate, followlinks=False):
                    current_path = Path(current)
                    for name in dirs:
                        entry = current_path / name
                        if entry.is_symlink():
                            raise ValueError('output directory contains a symlink')
                    for name in filenames:
                        entry = current_path / name
                        entry_st = entry.lstat()
                        if stat.S_ISLNK(entry_st.st_mode):
                            raise ValueError('output directory contains a symlink')
                        if not stat.S_ISREG(entry_st.st_mode):
                            raise ValueError('output directory contains a non-regular file')
                        files.append(entry)
                files.sort()
            elif st is not None and not stat.S_ISDIR(st.st_mode):
                raise ValueError('recursive output path is not a directory')
            if not files:
                rows.append({'path': item['path'], 'required': item.get('required', False), 'exists': False})
                if item.get('required'):
                    errors.append({'path': item['path'], 'error': 'empty_or_missing_directory'})
                continue
            children = [{**item, 'path': str(child.relative_to(root)), 'recursive': False} for child in files]
            child_rows, validation = collect_outputs(root, children)
            rows.extend(child_rows)
            errors.extend(validation['errors'])
            continue
        is_regular = st is not None and stat.S_ISREG(st.st_mode)
        if st is not None and not is_regular:
            raise ValueError('output path is not a regular file')
        row = {'path': item['path'], 'required': item.get('required', False), 'exists': is_regular}
        if is_regular:
            resolved_candidate = root.resolve() / candidate.relative_to(root)
            digest, size = file_sha256_and_size(resolved_candidate)
            row.update(size=size, sha256=digest)
            if row['size'] < item.get('min_bytes', 0):
                errors.append({'path': item['path'], 'error': 'too_small'})
        elif row['required']:
            errors.append({'path': item['path'], 'error': 'missing'})
        rows.append(row)
    return list({row['path']: row for row in rows}.values()), {'complete': not errors, 'errors': errors}
