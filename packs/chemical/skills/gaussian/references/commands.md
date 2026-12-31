# Operation entrypoints (gaussian)

[Chinese version](commands.zh-CN.md)

| Executor | Backend | Entrypoint | CLI |
| --- | --- | --- | --- |
| `chemical.electronic-gaussian@1` | `path_gaussian` | `../../scripts/gaussian/electronic.py` | `../../scripts/gaussian/electronic_cli.py` |
| `chemical.gaussian@1` | `gaussian` | `../../scripts/gaussian/run.py` | `../../scripts/gaussian/cli.py` |
| `chemical.gaussian-input@1` | `gaussian` | `../../scripts/gaussian/run.py` | `../../scripts/gaussian/cli.py` |
| `chemical.gaussian-raw@1` | `gaussian` | `../../scripts/gaussian/raw.py` | `../../scripts/gaussian/raw.py` |
| `chemical.gaussian-parse@1` | `structure` | `../../scripts/gaussian/parse.py` | `../../scripts/gaussian/parse.py` |
| `chemical.state-tracking@1` | `structure` | `../../scripts/gaussian/electronic.py` | `../../scripts/gaussian/electronic_cli.py` |
