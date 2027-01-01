"""Validate atom counts and element balance from immutable XYZ text inputs.

The model may propose the input JSON, but it cannot author the resulting
composition report.  The report is intentionally diagnostic on mismatch so a
workflow can preserve the evidence without treating a malformed endpoint as a
successful calculation.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "_shared"))
from xyz import read_xyz_frames_text, select_frame
from endpoint_balance_cli import parse_arguments


SCHEMA = "chemical-endpoint-balance-input/1"
REPORT_SCHEMA = "chemical-endpoint-balance/1"


def _parse_xyz(text: str) -> list[str]:
    try:
        _, _, atoms = select_frame(read_xyz_frames_text(text), "only")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid single-frame XYZ input: {exc}") from exc
    return [atom[0] for atom in atoms]


def _composition(symbols: list[str]) -> dict[str, int]:
    return dict(sorted(Counter(symbols).items()))


def _read_species(row: object, role: str) -> dict:
    if (not isinstance(row, dict) or not isinstance(row.get("name"), str)
            or not row["name"].strip() or not isinstance(row.get("content"), str)):
        raise ValueError(f"{role} entries require name and content strings")
    content = row["content"]
    symbols = _parse_xyz(content)
    return {
        "name": row["name"],
        "sha256": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "atom_count": len(symbols),
        "elements": _composition(symbols),
    }


def validate(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("input must be a JSON object")
    if value.get("schema_version") != SCHEMA:
        raise ValueError(f"{SCHEMA} required")
    reactants = value.get("reactants")
    products = value.get("products")
    if not isinstance(reactants, list) or not reactants or not isinstance(products, list) or not products:
        raise ValueError("reactants and products must be nonempty lists")
    topology = value.get("topology")
    match = re.fullmatch(r"([1-9][0-9]*)->([1-9][0-9]*)", topology) if isinstance(topology, str) else None
    if not match or len(reactants) != int(match.group(1)) or len(products) != int(match.group(2)):
        raise ValueError("topology must be M->N with positive integers matching reactants and products")
    r = [_read_species(row, "reactant") for row in reactants]
    p = [_read_species(row, "product") for row in products]
    reactant_total = Counter()
    product_total = Counter()
    for row in r:
        reactant_total.update(row["elements"])
    for row in p:
        product_total.update(row["elements"])
    reactant_total = dict(sorted(reactant_total.items()))
    product_total = dict(sorted(product_total.items()))
    return {
        "schema_version": REPORT_SCHEMA,
        "topology": topology,
        "verdict": "balanced" if reactant_total == product_total else "mismatch",
        "reactants": r,
        "products": p,
        "reactant_total": reactant_total,
        "product_total": product_total,
        "differences": {
            key: {"reactant": reactant_total.get(key, 0), "product": product_total.get(key, 0)}
            for key in sorted(set(reactant_total) | set(product_total)
                              ) if reactant_total.get(key, 0) != product_total.get(key, 0)
        },
    }


def run(args):
    value = json.loads(args.input.read_text(encoding="utf-8"))
    result = validate(value)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    run(parse_arguments())
