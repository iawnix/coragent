# 操作入口（gaussian）

[English version](commands.md)

| 执行器 | 后端 | 入口脚本 | 参数定义 |
| --- | --- | --- | --- |
| `chemical.electronic-gaussian@1` | `path_gaussian` | `../../scripts/gaussian/electronic.py` | `../../scripts/gaussian/electronic_cli.py` |
| `chemical.gaussian@1` | `gaussian` | `../../scripts/gaussian/run.py` | `../../scripts/gaussian/cli.py` |
| `chemical.gaussian-input@1` | `gaussian` | `../../scripts/gaussian/run.py` | `../../scripts/gaussian/cli.py` |
| `chemical.gaussian-raw@1` | `gaussian` | `../../scripts/gaussian/raw.py` | `../../scripts/gaussian/raw.py` |
| `chemical.gaussian-parse@1` | `structure` | `../../scripts/gaussian/parse.py` | `../../scripts/gaussian/parse.py` |
| `chemical.state-tracking@1` | `structure` | `../../scripts/gaussian/electronic.py` | `../../scripts/gaussian/electronic_cli.py` |
