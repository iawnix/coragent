import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "packs/chemical/scripts/validation/endpoint_balance.py"
sys.path.insert(0, str(SCRIPT.parent))


def run_checker(tmp_path, topology, products, reactants=None):
    reactants = reactants or [("reactant.xyz", "3\nreactant\nO 0 0 0\nH 0 0 1\nH 0 1 0\n")]
    payload = {
        "schema_version": "chemical-endpoint-balance-input/1",
        "topology": topology,
        "reactants": [{"name": name, "content": text} for name, text in reactants],
        "products": [{"name": name, "content": text} for name, text in products],
    }
    source = tmp_path / "input.json"
    output = tmp_path / "result.json"
    source.write_text(json.dumps(payload))
    result = subprocess.run([sys.executable, str(SCRIPT), "--input", str(source), "--output", str(output)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads(output.read_text())


def test_endpoint_balance_reports_matching_single_product(tmp_path):
    product = "3\nproduct\nH 0 1 0\nO 0 0 0\nH 0 0 1\n"
    report = run_checker(tmp_path, "1->1", [("product.xyz", product)])
    assert report["schema_version"] == "chemical-endpoint-balance/1"
    assert report["verdict"] == "balanced"
    assert report["reactant_total"] == {"H": 2, "O": 1}
    assert report["products"][0]["sha256"].startswith("sha256:")


def test_endpoint_balance_aggregates_two_products_and_reports_mismatch(tmp_path):
    product_1 = "2\nproduct 1\nO 0 0 0\nH 0 0 1\n"
    product_2 = "1\nproduct 2\nH 0 1 0\n"
    report = run_checker(tmp_path, "1->2", [("product_1.xyz", product_1), ("product_2.xyz", product_2)])
    assert report["verdict"] == "balanced"
    report = run_checker(tmp_path, "1->2", [("product_1.xyz", product_1), ("product_2.xyz", "1\nproduct 2\nO 0 1 0\n")])
    assert report["verdict"] == "mismatch"
    assert report["differences"]["H"]["reactant"] == 2


def test_endpoint_balance_accepts_trailing_blank_lines_heavy_elements_and_general_topology(tmp_path):
    reactants = [
        ("metal.xyz", "2\nmetal\nPt 0 0 0\nH 0 0 1\n\n"),
        ("ligand.xyz", "1\nligand\nH 0 1 0\n"),
    ]
    products = [
        ("product_a.xyz", "2\nproduct A\nPt 0 0 0\nH 0 0 1\n"),
        ("product_b.xyz", "1\nproduct B\nH 0 1 0\n\n"),
    ]
    report = run_checker(tmp_path, "2->2", products, reactants)
    assert report["verdict"] == "balanced"
    assert report["reactant_total"] == {"H": 2, "Pt": 1}


def test_endpoint_balance_rejects_multiple_frames_and_invalid_payload(tmp_path):
    multiple = "1\nfirst\nH 0 0 0\n1\nsecond\nH 0 0 1\n"
    source = tmp_path / "input.json"
    output = tmp_path / "result.json"
    payload = {
        "schema_version": "chemical-endpoint-balance-input/1", "topology": "1->1",
        "reactants": [{"name": "reactant.xyz", "content": multiple}],
        "products": [{"name": "product.xyz", "content": "1\nproduct\nH 0 0 0\n"}],
    }
    source.write_text(json.dumps(payload))
    result = subprocess.run([sys.executable, str(SCRIPT), "--input", str(source), "--output", str(output)],
                            capture_output=True, text=True)
    assert result.returncode != 0

    from endpoint_balance import validate
    with pytest.raises(ValueError, match="JSON object"):
        validate([])
    with pytest.raises(ValueError, match="topology"):
        validate({"schema_version": "chemical-endpoint-balance-input/1", "topology": "1->3",
                  "reactants": [{"name": "a", "content": "1\na\nH 0 0 0\n"}],
                  "products": [{"name": "b", "content": "1\nb\nH 0 0 0\n"}]})


def test_endpoint_balance_declared_closure_runs_without_source_tree(tmp_path):
    catalog = json.loads((ROOT / "packs/chemical/execution.json").read_text(encoding="utf-8"))
    entry = next(item for item in catalog["executors"] if item["id"] == "chemical.endpoint-balance")
    staged = tmp_path / "staged"
    for relative in entry["resources"]:
        destination = staged / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / "packs/chemical" / relative).read_bytes())
    payload = {
        "schema_version": "chemical-endpoint-balance-input/1", "topology": "1->1",
        "reactants": [{"name": "reactant.xyz", "content": "1\nreactant\nPt 0 0 0\n"}],
        "products": [{"name": "product.xyz", "content": "1\nproduct\nPt 0 0 0\n"}],
    }
    source = tmp_path / "input.json"
    output = tmp_path / "results" / "result.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    env = {"PATH": "", "PYTHONPATH": ":".join(str(staged / path) for path in entry["module_paths"])}
    result = subprocess.run(
        [sys.executable, str(staged / entry["entry"]), "--input", str(source), "--output", str(output)],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["verdict"] == "balanced"
