"""Checked input and native execution only. Keep the preparer's CLI import stdlib-only."""
import argparse
import re
import sys
from pathlib import Path


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(
        description="Run an explicit Gaussian input and retain raw files without parsing or output checks.",
        allow_abbrev=False,
    )
    parser.add_argument('--input-gjf', required=True)
    parser.add_argument('--executable', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--method', default='M062X')
    parser.add_argument('--basis', default='6-31G**')
    parser.add_argument('--charge', type=int, default=0)
    parser.add_argument('--multiplicity', type=int, default=1)
    parser.add_argument('--threads', type=int, required=True)
    parser.add_argument('--memory-mb', type=int, required=True)
    args = parser.parse_args(argv)
    if min(args.threads, args.memory_mb, args.multiplicity) < 1:
        parser.error('invalid multiplicity/resources')
    if not all(re.fullmatch(r'[A-Za-z0-9+*(),._-]+', value) for value in (args.method, args.basis)):
        parser.error('method/basis must be single Gaussian route tokens')
    return args


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
    from input_job import run_input

    raise SystemExit(run_input(parse_arguments(), execution_only=True))
