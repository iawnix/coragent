"""Read release-owned plugin declarations without loading plugin code."""
import json
from pathlib import Path


def bundled_plugins(root: Path):
    for manifest in sorted((root / 'packs').glob('*/plugin.json')):
        directory = manifest.parent
        if manifest.resolve() != manifest.absolute():
            raise ValueError(f'symlinked plugin manifest: {manifest}')
        host = json.loads(manifest.read_text())['extensions']['org.coragent']
        catalogs = []
        for relative in host.get('execution', []):
            path = directory / relative
            if (Path(relative).is_absolute() or '..' in Path(relative).parts
                    or path.resolve() != path.absolute() or not path.is_file()):
                raise ValueError(f'invalid bundled catalog: {relative}')
            catalogs.append(path)
        yield manifest, catalogs
