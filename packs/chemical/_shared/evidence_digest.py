"""Public chemical evidence uses the same SHA-256 spelling as collected Artifacts."""
import hashlib
from pathlib import Path
import re


def file_sha256(path):
    with Path(path).open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def normalize_sha256(value, *, legacy=False):
    """Only readers of historical records may accept bare lowercase hex."""
    if legacy and isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value):
        return "sha256:" + value
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError("expected sha256: followed by 64 lowercase hexadecimal digits")
    return value
