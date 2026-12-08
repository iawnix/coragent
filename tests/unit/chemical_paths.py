"""Canonical import roots for the reorganized chemical skill scripts."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "packs" / "chemical"
_RELATIVE_PATHS = (
    "_shared",
    "scripts/material-preparation/materials",
    "scripts/material-preparation/reaction",
    "scripts/material-preparation/geometry",
    "scripts/material-preparation/diagnostics",
    "scripts/material-preparation/tensor",
    "scripts/crest",
    "scripts/gaussian",
    "scripts/energetics",
    "scripts/validation",
    "scripts/candidate-generation/path",
    "scripts/candidate-generation/search",
    "scripts/candidate-generation/backends",
    "scripts/candidate-generation/neb",
    "scripts/reactive-geometry",
    "scripts/structure-assessment",
)


def configure() -> None:
    """Expose current skill subdirectories to direct unit imports."""
    for relative in reversed(_RELATIVE_PATHS):
        path = str(SKILLS / relative)
        if path not in sys.path:
            sys.path.insert(0, path)
