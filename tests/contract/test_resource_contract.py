"""Pi discovers Skills; scientific execution has an independent declaration."""
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from coragent_packaging.manifests._resources import validate_resources
from research_agent.foundation.plugins import discover_plugins

ROOT = Path(__file__).resolve().parents[2]


def test_resources_are_complete_and_match_their_bytes():
    validate_resources(ROOT)
    inventory = json.loads((ROOT / "packaging/coragent_packaging/manifests/resources.json").read_text())["files"]
    assert "apps/agent/prompts/coragent.md" in inventory
    for directory in ("skills/core", "apps/agent/prompts"):
        for path in (ROOT / directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                assert path.relative_to(ROOT).as_posix() in inventory
    packs = discover_plugins(package_root=ROOT, plugin_dirs=[ROOT / 'packs'], verify_resources=True)
    assert any(pack["id"] == "chemical" for pack in packs)


def test_execution_catalog_uses_its_own_schema_and_resources():
    schema = json.loads((ROOT / "backend/src/research_agent/application/execution_schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    package = json.loads((ROOT / "package.json").read_text())
    assert package["pi"]["extensions"] == []
    catalog_paths = [ROOT / relative for relative in package["coragent"]["execution"]]
    for pack in discover_plugins(package_root=ROOT, plugin_dirs=[ROOT / 'packs'], verify_resources=True):
        catalog_paths.extend(pack["execution"])
    assert catalog_paths
    for catalog_path in catalog_paths:
        catalog = json.loads(catalog_path.read_text())
        Draft202012Validator(schema).validate(catalog)
        for executor in catalog["executors"]:
            assert executor["resources"]
            assert not any(path.endswith("SKILL.md") for path in executor["resources"])
