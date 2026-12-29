"""Write the job.toml editor schema from its installation/runtime contract."""
import argparse
import importlib.util
import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--for-config', type=Path, metavar='TOML',
                        help='Print an editor schema with exact platform binding names to stdout')
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location('job_contract', ROOT / 'backend/src/research_agent/jobs/config_contract.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if args.for_config:
        try:
            with args.for_config.open('rb') as stream:
                platforms = tomllib.load(stream)['execution']['platforms']
            names = {name for platform in platforms.values() for name in platform.get('bindings', {}).keys()}
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
            parser.error(f'cannot read execution platforms from {args.for_config}: {error}')
        print(json.dumps(module.job_config_schema(binding_names=names), indent=2))
        return
    (ROOT / 'config/job.schema.json').write_text(json.dumps(module.job_config_schema(), indent=2) + '\n')

if __name__ == '__main__':
    main()
