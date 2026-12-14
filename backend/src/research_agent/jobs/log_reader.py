"""Bounded, symlink-safe job log reader (stdlib-only; also runnable remotely via `python3 -B -c`)."""
from __future__ import annotations

import base64
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any


DEFAULT_JOB_LOGS_LIMIT = 4096
MAX_JOB_LOGS_LIMIT = 65536


def empty_log_chunk() -> dict[str, Any]:
    return {
        "available": False,
        "text": "",
        "offset": 0,
        "size_bytes": 0,
        "identity": None,
        "reset": False,
        "truncated": False,
        "eof": True,
    }


def read_log_chunk(
    base_dir: str | Path,
    subdir: str,
    filename: str,
    *,
    offset: int | None = None,
    limit: int = DEFAULT_JOB_LOGS_LIMIT,
    identity: str | None = None,
    encode_base64: bool = False,
) -> dict[str, Any]:
    """Read a bounded slice of `<base_dir>/<subdir>/<filename>` using dir_fd + O_NOFOLLOW."""
    base_path = Path(base_dir)
    try:
        base_st = base_path.lstat()
    except FileNotFoundError:
        return empty_log_chunk()
    if stat.S_ISLNK(base_st.st_mode) or not stat.S_ISDIR(base_st.st_mode):
        raise ValueError("unsafe job log directory")
    dir_fd = os.open(str(base_path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            logs_fd = os.open(subdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            return empty_log_chunk()
        try:
            try:
                file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=logs_fd)
            except FileNotFoundError:
                return empty_log_chunk()
        finally:
            os.close(logs_fd)
    except OSError as exc:
        raise ValueError("unsafe job log path (symlink or inaccessible directory)") from exc
    finally:
        os.close(dir_fd)
    with os.fdopen(file_fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("job log is not a regular file")
        file_identity = f"{info.st_dev}:{info.st_ino}"
        reset = offset is not None and (offset > info.st_size or (identity is not None and identity != file_identity))
        start = max(0, info.st_size - limit) if offset is None else (0 if reset else offset)
        handle.seek(start)
        data = handle.read(limit)
        end = handle.tell()
        payload: dict[str, Any] = {
            "available": True,
            "offset": end,
            "size_bytes": info.st_size,
            "identity": file_identity,
            "reset": reset,
            "truncated": start > 0,
            "eof": end >= info.st_size,
        }
        if encode_base64:
            payload["data_b64"] = base64.b64encode(data).decode("ascii")
        else:
            payload["text"] = data.decode("utf-8", errors="replace")
        return payload


def remote_script_source() -> str:
    """Return this module's stdlib source for remote SSH execution without duplicating logic."""
    return Path(__file__).read_text(encoding="utf-8")


def _main(argv: list[str]) -> int:
    base, subdir, filename, off_s, lim_s, ident_s = argv[1:7]
    offset = None if off_s == "" else int(off_s)
    limit = int(lim_s)
    identity = None if ident_s == "" else ident_s
    try:
        chunk = read_log_chunk(base, subdir, filename, offset=offset, limit=limit, identity=identity, encode_base64=True)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    print(json.dumps(chunk))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
