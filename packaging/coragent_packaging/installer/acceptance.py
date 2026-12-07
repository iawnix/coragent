"""Public installation acceptance v1. JSON stdin/stdout when run as a script."""
from pathlib import Path
import sys


def accept_jobs(config, package, directory, targets, timeout, *, expected_node=None):
    from coragent_packaging.installer._job_acceptance import accept
    return accept(Path(config), Path(package), Path(directory), targets, timeout, expected_node=expected_node)


if __name__ == '__main__':
    import json
    package = Path(__file__).resolve().parents[3]
    for entry in (str(package / 'packaging'), str(package / 'backend/src')):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    protocol_out = sys.stdout
    sys.stdout = sys.stderr
    request = json.load(sys.stdin)
    result = accept_jobs(**request)
    protocol_out.write(json.dumps(result) + '\n')
    protocol_out.flush()
