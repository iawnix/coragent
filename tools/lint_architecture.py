#!/usr/bin/env python3
"""Enforce package ownership and the single production runtime boundary.

This check is intentionally source based.  It prevents a new implementation
from silently recreating the removed ``research_agent.application`` subpackages while the
single wheel ships one research_agent namespace.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))
from coragent_packaging.manifests.package_inventory import RETIRED_RUNTIME_PATHS

OLD_SUBPACKAGE = re.compile(
    r"\bresearch_agent_runtime\.(?:backends|analysis|remote|platforms|structures|reaction|pyscf|workspace|providers|io|path_safety|calculation_contracts|runtime)\b"
)


def _python_files(root: Path):
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def _imports(path: Path, *, backend: Path | None = None):
    """Resolve Python imports so relative imports obey the same layer rules."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            package = []
            if node.level and backend is not None:
                package = ['research_agent', *path.relative_to(backend).parts[:-1]]
                package = package[:len(package) - node.level + 1]
            base = '.'.join([*package, *([node.module] if node.module else [])])
            for alias in node.names:
                yield base if alias.name == '*' else '.'.join(filter(None, (base, alias.name))), node.lineno


def _execution_resources():
    """Only catalog-staged science runs remotely; report orchestration stays on the controller."""
    metadata = json.loads((ROOT / 'package.json').read_text())
    catalog_paths = [ROOT / declaration for declaration in metadata.get('coragent', {}).get('execution', [])]
    packs_root = ROOT / 'packs'
    if packs_root.is_dir():
        for pack_dir in sorted(p for p in packs_root.iterdir() if p.is_dir() and (p / 'plugin.json').is_file()):
            pack_manifest = json.loads((pack_dir / 'plugin.json').read_text())['extensions']['org.coragent']
            catalog_paths.extend(pack_dir / declaration for declaration in pack_manifest.get('execution', []))
    paths = set()
    for catalog_path in catalog_paths:
        catalog = json.loads(catalog_path.read_text())
        for descriptor in catalog['executors']:
            paths.update(catalog_path.parent / resource for resource in descriptor['resources'])
        for descriptor in catalog['validators']:
            paths.add(catalog_path.parent / descriptor['entry'])
            paths.update(catalog_path.parent / resource['path'] for resource in descriptor.get('resources', {}).values())
    return sorted(path for path in paths if path.suffix == '.py')


def check_ownership() -> list[str]:
    """Check source dependencies, not runtime payloads or compatibility aliases."""
    errors = []
    backend = ROOT / "backend/src/research_agent"
    allowed = {
        "foundation": {"foundation"},
        "configuration": {"configuration", "foundation"},
        "artifacts": {"artifacts", "foundation"},
        "research": {"research", "artifacts", "foundation"},
        "jobs": {"jobs", "foundation"},
        "integrations": {"integrations", "configuration", "foundation"},
        "application": {"application", "foundation", "configuration", "artifacts", "jobs", "research", "integrations"},
        "public": {"public", "application", "foundation", "configuration", "artifacts", "jobs", "research", "integrations", "bootstrap"},
    }
    for path in _python_files(backend):
        owner = path.relative_to(backend).parts[0]
        for module, line in _imports(path, backend=backend):
            if module.split('.')[0] in {"coragent_packaging", "tools", "apps", "scripts", "skills", "packs"}:
                errors.append(f"backend imports delivery/development code: {path.relative_to(ROOT)}:{line}")
            if owner in allowed and module.startswith("research_agent.") and module.split('.')[1] not in allowed[owner]:
                errors.append(f"{owner} imports an upper layer: {path.relative_to(ROOT)}:{line}")
    # Science payloads and scheduler handlers execute without the controller.
    # Control-side skills may compose research and delivery through application.
    independent = [
        *_execution_resources(),
        ROOT / 'packs/batch-schedulers/scripts/batch.py',
        ROOT / 'packs/batch-schedulers/scripts/tri.py',
    ]
    independent_set = {p.resolve() for p in independent}
    for path in independent:
        for module, line in _imports(path):
            if module.split('.')[0] in {'research_agent', 'coragent_packaging', 'apps', 'tools'}:
                errors.append(f"execution payload imports the controller: {path.relative_to(ROOT)}:{line}")
    # Controller-side plugin scripts may only use research_agent.public, never Core
    # internals, packaging internals, or another plugin's private libraries.
    packs_root = ROOT / "packs"
    if packs_root.is_dir():
        for pack_dir in sorted(p for p in packs_root.iterdir() if p.is_dir() and (p / "plugin.json").is_file()):
            manifest = json.loads((pack_dir / "plugin.json").read_text())
            ext = manifest.get("extensions", {}).get("org.coragent", {})
            pack_skills = ext.get("skills", [])
            if pack_skills and pack_skills != ["skills"]:
                errors.append(f"bundled pack must place Skills under skills/: {pack_dir.relative_to(ROOT)}/plugin.json ({pack_skills!r})")
            if (pack_dir / pack_dir.name).is_dir():
                errors.append(f"bundled pack has redundant nested directory {pack_dir.name}/{pack_dir.name}: {pack_dir.relative_to(ROOT)}")
        for path in _python_files(packs_root):
            if path.resolve() in independent_set or path == ROOT / "packs/qrun/scripts/qrun.py":
                continue
            owner_pack = path.relative_to(packs_root).parts[0]
            for module, line in _imports(path):
                parts = module.split('.')
                if parts[0] in {'coragent_packaging', 'apps', 'tools'}:
                    errors.append(f"plugin script imports internal package {module!r}: {path.relative_to(ROOT)}:{line}")
                elif parts[0] == 'research_agent' and (len(parts) < 2 or parts[1] != 'public'):
                    errors.append(f"plugin script imports Core internal {module!r} instead of research_agent.public: {path.relative_to(ROOT)}:{line}")
                elif parts[0] == 'notify_lib' and owner_pack != 'email':
                    errors.append(f"plugin script imports private email library {module!r}: {path.relative_to(ROOT)}:{line}")
    for path in (ROOT / "apps").rglob("*.py"):
        if re.search(r"(?:from|import)\s+(?:coragent_packaging|tools|scripts)\b", path.read_text()):
            errors.append(f"application imports packaging/development code: {path.relative_to(ROOT)}")
    for path in (ROOT / "apps/agent/host").rglob("*.mjs"):
        if "@earendil-works/pi-durable" in path.read_text():
            errors.append(f"Host owns Pi durable state: {path.relative_to(ROOT)}")
    for name in ("assessment", "recovery", "execution-plan", "execution-selection", "projection"):
        path = ROOT / f"apps/agent/tasks/{name}.mjs"
        if re.search(r'from\s+[\'"][^\'\"]*(?:pi-durable|/runtime/|/host/)', path.read_text()):
            errors.append(f"task policy imports session infrastructure: {path.relative_to(ROOT)}")
    # Qrun must remain a standalone stdlib-only executable that can be exported/deployed without CoRAgent.
    qrun_path = ROOT / "packs/qrun/scripts/qrun.py"
    stdlib = sys.stdlib_module_names | {"__future__"}
    for module, line in _imports(qrun_path):
        top = module.split(".")[0]
        if top not in stdlib:
            errors.append(f"standalone qrun imports non-stdlib module {top!r}: {qrun_path.relative_to(ROOT)}:{line}")
    # Generic compute installer must discover domain config sections from Plugins, never hardcode chemical backends.
    job_install_path = ROOT / "packaging/coragent_packaging/installer/_job_install.py"
    job_install_text = job_install_path.read_text(encoding="utf-8")
    for forbidden in ("CORAGENT_NAME_RESOLVER_CONFIG", "cache/name-resolver", ".get('structure')", '.get("structure")'):
        if forbidden in job_install_text:
            errors.append(f"generic compute installer hardcodes domain-specific identifier {forbidden!r}: {job_install_path.relative_to(ROOT)}")
    for relative in ('backend/src/research_agent/jobs/qrun.py',
                     'packaging/coragent_packaging/installer/verify_tri_nodes.py',
                     'backend/src/research_agent/integrations/email_config.py',
                     'backend/src/research_agent/bootstrap/name_resolver_config.py',
                     'skills/core/email', 'skills/core/batch-schedulers'):
        if (ROOT / relative).exists():
            errors.append('optional integration leaked into core: ' + relative)
    for path in _python_files(ROOT / 'packaging/coragent_packaging/installer'):
        for module, line in _imports(path):
            if module.split('.')[0] in {'packs', 'skills'}:
                errors.append(f'installer imports optional implementation: {path.relative_to(ROOT)}:{line}')
        if any(marker in path.read_text() for marker in ('verify_tri_nodes', 'verify-tri')):
            errors.append('core installer owns TRI-specific acceptance: ' + str(path.relative_to(ROOT)))
    scheduler_contract = ROOT / 'backend/src/research_agent/jobs/config_contract.py'
    for node in ast.walk(ast.parse(scheduler_contract.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in {'qrun', 'tri', 'slurm', 'pbs', 'torque'}:
            errors.append('core scheduler contract names a concrete adapter: ' + str(node.lineno))
    # Controller-side public Python API must stay strictly domain/plugin-agnostic with explicit __all__.
    public_exports: dict[str, set[str]] = {}
    public_dir = ROOT / 'backend/src/research_agent/public'
    forbidden_public_markers = ('Email delivery', 'email_v1', 'CORAGENT_TRI_NODE', 'coragent-tri-', 'executor=tri', 'chemical', 'xtb', 'qrun')
    for path in _python_files(public_dir):
        text = path.read_text(encoding='utf-8')
        tree = ast.parse(text)
        mod_name = 'research_agent.public' if path.name == '__init__.py' else f'research_agent.public.{path.stem}'
        all_node = next(
            (n.value for n in tree.body if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == '__all__' for t in n.targets)),
            None,
        )
        if all_node is None:
            errors.append(f'public API module missing explicit __all__: {path.relative_to(ROOT)}')
        else:
            try:
                exported = ast.literal_eval(all_node)
                if not isinstance(exported, (list, tuple)) or any(not isinstance(x, str) or x.startswith('_') for x in exported):
                    raise ValueError()
                public_exports[mod_name] = set(exported)
            except Exception:
                errors.append(f'public API module has invalid __all__: {path.relative_to(ROOT)}')
        for marker in forbidden_public_markers:
            if marker in text:
                errors.append(f'public API module leaks plugin-specific marker {marker!r}: {path.relative_to(ROOT)}')
    if packs_root.is_dir():
        for path in _python_files(packs_root):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module in public_exports:
                    allowed_names = public_exports[node.module]
                    for alias in node.names:
                        if alias.name == '*' or (alias.name not in allowed_names and f'{node.module}.{alias.name}' not in public_exports):
                            errors.append(f'plugin script imports non-public symbol {alias.name!r} from {node.module}: {path.relative_to(ROOT)}:{node.lineno}')
    # Validate every package declaration through the same resolver, including
    # arbitrary provider and adapter names, rather than a fixed integration list.
    sys.path.insert(0, str(ROOT / 'backend/src'))
    from research_agent.foundation.plugins import verify_plugin
    for manifest in sorted((ROOT / 'packs').glob('*/plugin.json')):
        try:
            plugin = verify_plugin(manifest.parent)
        except ValueError as error:
            errors.append(f'invalid extension {manifest.parent.name}: {error}')
            continue
        for kind in ('providers', 'adapters'):
            for entry in plugin[kind].values():
                for arg in entry['command']:
                    if arg.startswith('{plugin}/') and arg.endswith('.py'):
                        path = plugin['root'] / arg[9:]
                        for module, line in _imports(path):
                            if module.split('.')[0] in {'research_agent', 'coragent_packaging', 'apps', 'tools'}:
                                errors.append(f'provider imports controller: {path.relative_to(ROOT)}:{line}')
    if 'discover_plugin_roots' in (ROOT / 'apps/agent/resources/plugins.mjs').read_text():
        errors.append('Node duplicates canonical plugin discovery')
    return errors


def check() -> list[str]:
    errors: list[str] = check_ownership()
    old_roots = [
        ROOT / "backend" / "src" / "research_agent" / "application" / name
        for name in ("backends", "analysis", "remote", "platforms", "structures", "reaction", "pyscf", "workspace", "providers", "io.py", "path_safety.py", "calculation_contracts.py", "runtime")
    ]
    for path in old_roots:
        if path.exists() and (path.is_file() or any(path.rglob("*.py"))):
            errors.append(f"removed research_agent.application implementation remains: {path.relative_to(ROOT)}")

    memory_root = ROOT / "backend" / "src" / "research_agent" / "research"
    for path in _python_files(memory_root):
        text = path.read_text(encoding="utf-8")
        if re.search(r"(?:from|import)\s+(?:research_agent\.(?:application|jobs)|chemical_runtime|research_compute)\b", text):
            errors.append(f"research_agent.research imports an execution namespace: {path.relative_to(ROOT)}")
    for namespace in ("artifacts", "foundation"):
        for path in _python_files(ROOT / "backend/src/research_agent" / namespace):
            if re.search(r"(?:from|import)\s+(?:research_agent\.research|research_agent\.application)\b", path.read_text()):
                errors.append(f"storage/foundation imports research policy: {path.relative_to(ROOT)}")
    for relative in RETIRED_RUNTIME_PATHS:
        path = ROOT / relative
        if path.is_file() or (path.is_dir() and any(
            item.is_file() and item.suffix in {".py", ".mjs", ".mts", ".cjs", ".cts", ".js", ".ts", ".jsx", ".tsx", ".json"}
            for item in path.rglob("*")
        )):
            errors.append(f"retired implementation remains: {relative}")
    for root in (ROOT / "backend/src", ROOT / "packages", ROOT / "apps", ROOT / "packaging", ROOT / "tools"):
        for path in _python_files(root):
            text = path.read_text(encoding="utf-8")
            if OLD_SUBPACKAGE.search(text):
                errors.append(f"removed research_agent.application subpackage reference: {path.relative_to(ROOT)}")
    required = (
        ROOT / "backend" / "src" / "research_agent" / "foundation" / "io.py",
        ROOT / "backend" / "src" / "research_agent" / "research" / "nodes.py",
        ROOT / "backend" / "src" / "research_agent" / "jobs" / "manager.py",
        ROOT / "backend" / "src" / "research_agent" / "bootstrap" / "launcher.py",
    )
    for path in required:
        if not path.is_file():
            errors.append(f"canonical implementation is missing: {path.relative_to(ROOT)}")

    # Pi SDK is the only production Agent Runtime. Keep runtime selection
    # installation-owned and prevent the removed standalone Compute/Review
    # session loops from returning.
    for relative in (
        Path("packages/agent-runtime/agents/compute") / "runtime.ts",
        Path("packages/agent-runtime/agents/review") / "runtime.ts",
    ):
        path = ROOT / relative
        if path.exists():
            errors.append(f"duplicate Pi sub-agent runtime remains: {relative}")
    forbidden_runtime_markers = (
        "CORAGENT_" + "RUNTIME_MODULE",
        "CORAGENT_" + "KERNEL_MODULE",
        "load_pi_" + "runtime(",
    )
    for root in (ROOT / "apps", ROOT / "packages", ROOT / "packaging"):
        for path in sorted(root.rglob("*.mjs")):
            if any(part in {"node_modules", ".git"} for part in path.parts):
                continue
            text = path.read_text(encoding="utf-8")
            for marker in forbidden_runtime_markers:
                if marker in text:
                    errors.append(f"removed alternate Pi runtime boundary {marker!r}: {path.relative_to(ROOT)}")
    app_server = ROOT / "apps/agent/main.mjs"
    if "source-root" in app_server.read_text(encoding="utf-8"):
        errors.append("pi-app-server exposes a replaceable source-root option")
    for path in (ROOT / "apps/agent").rglob("*.mjs"):
        if path.relative_to(ROOT).as_posix() == "apps/agent/runtime/source.mjs":
            continue
        if re.search(r"packages/(?:coding-agent|durable|ai|tui)/src/", path.read_text()):
            errors.append(f"Pi private source path outside adapter: {path.relative_to(ROOT)}")
    return errors


def main() -> int:
    errors = check()
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("architecture boundaries: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
