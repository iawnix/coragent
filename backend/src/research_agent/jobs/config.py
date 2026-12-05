"""Construct transport-independent Job platforms from installation settings."""
from __future__ import annotations

import os
from pathlib import Path

from .config_contract import (
    binding_digest, configured_targets, default_target, load_job_config, resolve_job_config_path,
)
from .external import ExternalJobPlatform
from .platform import ExecutionPlatform


def platforms_from_settings(settings) -> tuple[dict[str, ExecutionPlatform], str]:
    platforms = {}
    for name, target in configured_targets(settings).items():
        platform = ExternalJobPlatform(target, platform_name=name)
        platform.scope = target["kind"]
        platform.driver = "external"
        platform.cluster_name = target.get("cluster_name")
        platform.target_config_digest = binding_digest(target)
        platforms[name] = platform
    return platforms, default_target(settings)


def platforms_from_config(path: str | Path | None = None) -> tuple[dict[str, ExecutionPlatform], str]:
    configured = resolve_job_config_path(path, required=True)
    return platforms_from_settings(load_job_config(configured))
