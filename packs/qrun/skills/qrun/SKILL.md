---
name: qrun
description: Install and operate a standalone local or SSH Qrun queue through the external Job protocol.
---
# Qrun

[Chinese version](SKILL.zh-CN.md)

The standalone executable is `../../scripts/qrun.py`. Deploy it explicitly through `install.sh resource apply` with provider `qrun.pool` and a JSON spec declaring state/work roots and capacity. Installing this plugin does not start a daemon. Configure an execution target with an explicit handler argv. Use the generic Job tools for task-bound submissions, observation, cancellation and recovery.

See [pool setup, queue operations and recovery](references/operations.md).
