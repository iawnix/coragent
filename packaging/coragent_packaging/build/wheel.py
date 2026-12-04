"""Build the Python distribution; validation contracts live in manifests."""
from __future__ import annotations
import base64
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any
import zipfile
from coragent_packaging.manifests._wheel import (
    PYTHON_DISTRIBUTION, SOURCE_DATE_EPOCH, WheelContractError,
    _wheel_package_names, inspect_wheel, package_identity, source_payload_sha256,
)

def build_wheel(
    package_root: str | Path,
    output_dir: str | Path,
    *,
    python: str | Path = sys.executable,
) -> dict[str, Any]:
    """Build one deterministic wheel from a temporary writable source copy."""

    root = Path(package_root).expanduser().resolve()
    destination = Path(output_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    existing = sorted(path.name for path in destination.glob("*.whl"))
    if existing:
        raise WheelContractError(f"wheel output directory is not empty: {', '.join(existing)}")

    with tempfile.TemporaryDirectory(prefix="coragent-wheel-source-") as temporary:
        source = Path(temporary) / "source"
        source.mkdir()
        project = root / "backend"
        shutil.copy2(project / "pyproject.toml", source / "pyproject.toml")
        shutil.copytree(project / "src", source / "src",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*.egg-info"))

        environment = dict(os.environ)
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["PYTHONNOUSERSITE"] = "1"
        environment["SOURCE_DATE_EPOCH"] = SOURCE_DATE_EPOCH
        completed = subprocess.run(
            [
                str(Path(python).expanduser()),
                "-m",
                "pip",
                "wheel",
                "--disable-pip-version-check",
                "--no-build-isolation",
                "--no-deps",
                "--no-cache-dir",
                "--wheel-dir",
                str(destination),
                str(source),
            ],
            cwd=source,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if completed.returncode != 0:
            _build_stdlib_wheel(root, source, destination)

    created = list(destination.glob("*.whl"))
    if len(created) != 1:
        names = ", ".join(sorted(path.name for path in created)) or "none"
        raise WheelContractError(f"wheel build must create exactly one artifact; found: {names}")
    descriptor = inspect_wheel(created[0])
    package = package_identity(root)
    if descriptor["name"] != PYTHON_DISTRIBUTION or descriptor["version"] != package["version"].replace("-rc.", "rc"):
        raise WheelContractError("wheel identity does not match package.json")
    source_digest = source_payload_sha256(root, package_names=_wheel_package_names(created[0]))
    if descriptor["payload_sha256"] != source_digest:
        raise WheelContractError("wheel payload does not match the authored Python source")
    return descriptor


def _build_stdlib_wheel(root: Path, source: Path, destination: Path) -> Path:
    """Build a deterministic PEP 427 pure-Python wheel using stdlib when host pip/setuptools is missing or old."""
    pyproject = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    dist_name = str(project["name"])
    version_file = (source / "src/research_agent/_version.py").read_text(encoding="utf-8")
    match = re.search(r"""__version__\s*=\s*['"]([^'"]+)['"]""", version_file)
    if not match:
        raise WheelContractError("cannot resolve __version__ from research_agent/_version.py")
    version = match.group(1)
    package_data = pyproject.get("tool", {}).get("setuptools", {}).get("package-data", {})
    allowed_data: set[str] = set()
    for pkg, patterns in package_data.items():
        prefix = pkg.replace(".", "/")
        for pat in patterns:
            allowed_data.add(f"{prefix}/{pat}")
    src_root = source / "src"
    entries: list[tuple[str, bytes]] = []
    for path in sorted(src_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src_root).as_posix()
        if rel.endswith(".py") or rel in allowed_data:
            entries.append((rel, path.read_bytes()))
    dist_info = f"{dist_name}-{version}.dist-info"
    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
        f"Summary: {project.get('description', '')}",
        f"License: {project.get('license', '')}",
        f"Requires-Python: {project.get('requires-python', '>=3.11')}",
    ]
    for dep in project.get("dependencies", []):
        metadata_lines.append(f"Requires-Dist: {dep}")
    entries.append((f"{dist_info}/METADATA", ("\n".join(metadata_lines) + "\n").encode("utf-8")))
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: coragent-stdlib-wheel\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    entries.append((f"{dist_info}/WHEEL", wheel_meta))
    scripts = project.get("scripts", {})
    if scripts:
        ep_lines = ["[console_scripts]"] + [f"{k} = {v}" for k, v in sorted(scripts.items())]
        entries.append((f"{dist_info}/entry_points.txt", ("\n".join(ep_lines) + "\n").encode("utf-8")))
    record_lines: list[str] = []
    for arcname, content in entries:
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
        record_lines.append(f"{arcname},sha256={digest},{len(content)}")
    record_name = f"{dist_info}/RECORD"
    record_lines.append(f"{record_name},,")
    entries.append((record_name, ("\n".join(record_lines) + "\n").encode("utf-8")))
    wheel_path = destination / f"{dist_name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname, content in entries:
            info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    return wheel_path
