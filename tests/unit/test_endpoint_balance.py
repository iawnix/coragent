import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "packs/chemical/scripts/validation/endpoint_balance.py"


def run_checker(tmp_path, topology, products):
    reactant = "3\nreactant\nO 0 0 0\nH 0 0 1\nH 0 1 0\n"
    payload = {
        "schema_version": "chemical-endpoint-balance-input/1",
        "topology": topology,
        "reactants": [{"name": "reactant.xyz", "content": reactant}],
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
