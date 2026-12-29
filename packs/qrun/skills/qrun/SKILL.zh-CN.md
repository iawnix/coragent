---
name: qrun
description: 通过通用 Job 协议安装和操作本地或 SSH Qrun 队列。
---
# Qrun

[English version](SKILL.md)

独立程序是 `../../scripts/qrun.py`。通过 `install.sh resource apply` 调用 `qrun.pool` Provider 显式部署，使用 JSON spec 指定状态目录、工作目录与容量。安装插件不会启动守护进程。执行目标必须配置明确的 handler argv；任务中的提交、查询、取消和恢复使用通用 Job 工具。

配置与操作详见[资源池、队列及恢复](references/operations.zh-CN.md)。
