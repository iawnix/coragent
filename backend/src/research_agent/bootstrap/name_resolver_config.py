"""Load the optional installed Domain Pack's name resolver configuration contract."""
from __future__ import annotations

from research_agent.foundation.packs import validate_pack_config_section


def parse_config(value, *, package_root=None, pack_dirs=None, install_root=None):
    if package_root is None:
        from .env import resolve_package_root
        package_root = resolve_package_root()
    return validate_pack_config_section(
        "name_resolver",
        value,
        package_root=package_root,
        install_root=install_root,
        pack_dirs=pack_dirs,
    )
