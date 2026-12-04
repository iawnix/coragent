"""Standard-library-only CLI contract for reaction-attempt physical diagnostics."""

from __future__ import annotations

import argparse
from pathlib import Path


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(
        description="Summarize trajectory drift, gradients, imaginary-mode character, and unintended shifts for LLM reflection",
        allow_abbrev=False,
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser.parse_args(argv)
