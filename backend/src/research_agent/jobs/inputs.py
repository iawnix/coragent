"""Byte identity for immutable Job inputs, including directory resources."""
import hashlib
from research_agent.foundation.io import file_sha256
import json


def content_digest(path):
    if path.is_file():
        return file_sha256(path)
    manifest = {str(f.relative_to(path)): file_sha256(f)
                for f in sorted(path.rglob("*")) if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc"}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
