"""CLI contract for deterministic reactant/product endpoint validation."""
import argparse
from pathlib import Path


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate exact XYZ endpoint text and report aggregate element balance.",
        epilog=("Input JSON requires schema_version=chemical-endpoint-balance-input/1, topology=M->N, "
                "reactants and products arrays of {name, content} single-frame XYZ records."),
        allow_abbrev=False)
    parser.add_argument("--input", type=Path, required=True,
                        help="JSON input file containing the endpoint-balance schema")
    parser.add_argument("--output", type=Path, required=True,
                        help="JSON report path to create")
    return parser.parse_args(argv)


if __name__ == "__main__":
    parse_arguments()
