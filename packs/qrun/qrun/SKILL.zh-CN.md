---
name: qrun
description: 通过通用 Job 协议安装和操作本地或 SSH Qrun 队列。
---
# Qrun

独立程序是 `../scripts/qrun.py`。使用 `install.sh qrun` 显式导出或安装。安装插件不会启动守护进程。执行目标必须配置明确的 handler argv；任务中的提交、查询、取消和恢复使用通用 Job 工具。
