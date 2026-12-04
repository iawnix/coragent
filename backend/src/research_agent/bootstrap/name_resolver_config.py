"""Load the optional installed Domain Pack's name resolver configuration contract."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from research_agent.foundation.packs import discover_packs


def parse_config(value, *, package_root=None, pack_dirs=None, install_root=None):
    if package_root is None:
        from .env import resolve_package_root
        package_root = resolve_package_root()
    providers = [
        pack["name_resolver_config"]
        for pack in discover_packs(package_root=package_root, install_root=install_root, pack_dirs=pack_dirs)
        if pack.get("name_resolver_config") is not None
    ]
    if not providers:
        if not value:
            return {}
        raise ValueError(
            "name_resolver configuration requires an installed Domain Pack providing name_resolver_config (e.g. chemical)"
        )
    if len(providers) > 1:
        raise ValueError("multiple Domain Packs provide name_resolver_config")
    source = Path(providers[0])
    spec = importlib.util.spec_from_file_location("coragent_name_resolver_config", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.parse_name_resolver_config(value)
