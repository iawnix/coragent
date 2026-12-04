"""Discover an already-installed CoRAgent Link Relay.

The Relay is intentionally installed separately from a CoRAgent Host.  This small
module only reads its installation and service metadata so the Host installer
can reuse a local Relay instead of asking for a URL that is already available
on the machine.
"""

from __future__ import annotations


import os
import shlex
from pathlib import Path
from typing import Any


DEFAULT_RELAY_ROOTS = (
    Path("/opt/coragent-relay"),
    Path.home() / ".local/share/coragent-relay",
)


def discover_link_relay(root: str | os.PathLike[str] | None = None) -> dict[str, str] | None:
    """Return metadata for the first usable local Relay installation.

    A Relay is usable for Host enrollment when its CLI and a public URL are
    available.  The state database is included when it can be inferred, but
    discovery does not require opening or modifying the database.
    """

    candidates = (_normalise_root(root),) if root else DEFAULT_RELAY_ROOTS
    for candidate in candidates:
        if candidate is None:
            continue
        result = _inspect_root(candidate)
        if result is not None:
            return result
    return None


def _normalise_root(value: str | os.PathLike[str]) -> Path | None:
    text = os.fspath(value).strip()
    if not text:
        return None
    return Path(text).expanduser().resolve()


def _inspect_root(root: Path) -> dict[str, str] | None:
    service_root = root / "current" / "apps/relay"
    cli = service_root / "cli.mjs"
    if not cli.is_file() or cli.is_symlink():
        return None

    xdg_config = Path((os.environ.get("XDG_CONFIG_HOME") or "").strip() or (Path.home() / ".config"))
    unit_paths = (
        root / "coragent-relay.service",
        xdg_config / "systemd/user/coragent-relay.service",
        Path("/etc/systemd/system/coragent-relay.service"),
    )
    unit_text = ""
    resolved_root = root.resolve()
    resolved_service_root = (root / "current/apps/relay").resolve()
    for unit in unit_paths:
        try:
            if unit.is_file() and not unit.is_symlink():
                candidate = unit.read_text(encoding="utf-8")
                working_dir = next(
                    (line.split("=", 1)[1].strip() for line in candidate.splitlines() if line.startswith("WorkingDirectory=")),
                    None,
                )
                if working_dir:
                    resolved_wd = Path(working_dir).expanduser().resolve()
                    if resolved_wd not in {resolved_root, resolved_service_root} and not resolved_wd.is_relative_to(resolved_root):
                        continue
                unit_text = candidate
                break
        except (OSError, UnicodeDecodeError):
            continue

    public_url = _unit_argument(unit_text, "public-url")
    if not public_url:
        return None
    state = _unit_argument(unit_text, "state")
    state_path = Path(state).expanduser() if state else _default_state_paths(root)[0]
    if not state_path.is_absolute():
        state_path = state_path.resolve()
    result: dict[str, str] = {
        "root": str(root),
        "service_root": str(service_root),
        "cli": str(cli),
        "relay_url": public_url.rstrip("/"),
    }
    result["state"] = str(state_path)
    return result


def _unit_argument(text: str, name: str) -> str | None:
    if not text:
        return None
    for line in text.splitlines():
        try:
            words = shlex.split(line, comments=False, posix=True)
        except ValueError:
            continue
        for index, word in enumerate(words):
            prefix = f"--{name}="
            if word.startswith(prefix):
                return word[len(prefix) :]
            if word == f"--{name}" and index + 1 < len(words):
                return words[index + 1]
    return None


def _default_state_paths(root: Path) -> list[Path]:
    return [
        root.parent / "coragent-link-state" / "relay.db",
        root / "state" / "relay.db",
        Path("/var/lib/coragent-relay/relay.db"),
        Path.home() / ".local/state/coragent-relay/relay.db",
    ]


__all__ = ["DEFAULT_RELAY_ROOTS", "discover_link_relay"]
