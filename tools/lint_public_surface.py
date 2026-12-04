#!/usr/bin/env python3
"""Check terminology in user guides and research Skills."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_PATTERNS = (
    "README*.md", "skills/**/*.md", "packs/**/*.md", "docs/ARCHITECTURE*.md",
    "docs/TERMINAL*.md", "docs/INSTALLATION*.md", "docs/MAINTAINER_GUIDE*.md",
    "docs/CORAGENT_LINK*.md", "apps/web/README*.md",
)
RULES = (
    (re.compile(r"\b(?:ResearchAgent|TS Phone|TSWeb|research-agent|RESEARCH_AGENT_\w*)\b"),
     "retired public identity: use CoRAgent, CoRHub, coragent or CORAGENT_"),
    (re.compile(r"\brequired_gates\b", re.I),
     "retired field: describe the scoped Gate contract"),
    (re.compile(r"\bevidence\s+(?:layers?|roles?)\b", re.I),
     "ambiguous evidence category: name Artifact, FactFinding, or IssueFinding"),
    (re.compile(r"\bts-reviewers\b", re.I),
     "unregistered public name: use Review or review"),
    (re.compile(r"\b(?:stage_router|gate_router)\b", re.I),
     "retired routing concept: Root chooses the next research action"),
)


def public_files(root: Path) -> list[Path]:
    return sorted({path for pattern in PUBLIC_PATTERNS for path in root.glob(pattern) if path.is_file()})


def lint_text(text: str) -> list[tuple[int, str]]:
    findings = []
    for line_number, line in enumerate(text.splitlines(), 1):
        for pattern, reason in RULES:
            if pattern.search(line):
                findings.append((line_number, reason))
    return findings


def check_public_surface(root: Path) -> list[str]:
    findings = []
    for path in public_files(root):
        findings.extend(
            f"{path.relative_to(root)}:{line}: {reason}"
            for line, reason in lint_text(path.read_text(encoding="utf-8"))
        )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if not (root / "README.md").is_file() or not (root / "skills/core/research-workflow/SKILL.md").is_file():
        parser.error("root must contain README.md and the orchestration Skill")
    findings = check_public_surface(root)
    if findings:
        print("\n".join(findings))
        return 1
    print(f"public terminology check passed: {len(public_files(root))} documents")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
