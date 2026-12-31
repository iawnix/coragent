"""Analyze an existing Gaussian log without a Gaussian installation or submission."""
import argparse
import hashlib
import sys
from pathlib import Path


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--log', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--section-index', type=int, help='Zero-based section, defaults to the final section')
    parser.add_argument('--expected-route', help='Compare the selected section with this route')
    args = parser.parse_args(argv)
    if args.section_index is not None and args.section_index < 0:
        parser.error('section index must be non-negative')
    return args


def main(args):
    from science import write_json

    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError('output directory must be empty')
    report = {
        'schema_version': 'gaussian-log-analysis/1',
        'scientific_validation': 'not_assessed', 'section_index': args.section_index,
    }
    try:
        with args.log.open('rb') as stream:
            report['source_sha256'] = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()
        from gaussian_io import parse_log, write_xyz
        if not args.log.stat().st_size:
            raise ValueError('empty Gaussian log')
        parsed = parse_log(args.log, section_index=args.section_index, expected_route=args.expected_route)
        write_json(out / 'parsed.json', parsed)
        if parsed['atoms']:
            write_xyz(out / 'last_geometry.xyz', parsed['atoms'], 'Last observed geometry, see parsed.json')
        report.update(parsing={'status': 'completed'}, summary=parsed['summary'])
    except Exception as exc:
        report.update(parsing={'status': 'failed', 'exception_type': type(exc).__name__, 'message': str(exc)})
        write_json(out / 'result.json', report)
        print(str(exc), file=sys.stderr)
        return 1
    write_json(out / 'result.json', report)
    return 0


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '_shared'))
    raise SystemExit(main(parse_arguments()))
