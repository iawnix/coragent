---
name: execution-platforms
description: 选择命名本机或 SSH 计算平台、调度入口、软件环境和存储；查询资源并协调多平台任务放置与产物交接。
---

# 计算平台

[English version](SKILL.md)

使用 `job_platforms` 发现已配置的平台与调度入口。平台管理连接、公共软件环境和存储；
入口选择调度适配器。`local`／`ssh` 表示到达提交端的方式，与所配置的调度器执行器相互独立。

使用 `execution_target: {"platform":"<platform>","scheduler_entry":"<entry>"}`（例如 `{"platform":"compute-a","scheduler_entry":"pool"}`）选择位置，
不要拼成单个组合标签。省略入口表示使用该平台的默认入口。
名称与别名由 `task_begin` 和 `task_update`（`bind_execution`、`refine`、`set_execution_plan`）自动解析；歧义或不可用入口必须在提交前解决。
平台繁忙不代表获准把计算或数据移到其他平台。

普通研究 Task 没有计算位置。实际需要计算时先读取 `task_read`：若 `execution_selection` 为 null，
以当前 `expected_revision` 调用 `task_update action=bind_execution`，传入所需 `execution_target`。
省略目标仅表示在原始用户要求约束下解析配置默认位置。明确调度器指令用 `execution_intent` 引用
任务真实来源原文。`task_begin` 提供这些字段时可立即绑定；首次 `set_execution_plan` 可同时绑定并
创建计划。准备请求和 `job_start` 前必须已有持久化绑定。后续改位置使用 `refine` 并引用新用户提交；
误读原指令时用 `correct_execution`、原始明确指令和纠错原因，不据此更换用户要求。

`job_resources` 返回调度适配器能提供的容量与用量（如资源池或逐节点 CPU/内存/GPU 可用量），未知值不是零，快照不保证作业立即获准运行。
`job_logs` 跨本机、SSH、staged 和 shared 平台有界只读查看 `stdout`/`stderr`/`scheduler_stdout`/`scheduler_stderr`。
`job_probe` 检查基础设施，不证明科学软件可用。准备前使用软件环境检查器；需要确认计算节点环境时，
提交实际的最小检查 Job。

普通 bash 始终在控制端执行。科学作业使用
`"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --platform <platform> --scheduler-entry <entry> ...`
准备。`--executor` 选择科学步骤，`--backend` 选择脚本使用的软件绑定，二者都不是调度入口选择参数。
将返回的请求文件与摘要原样交给 `job_start`。
Task 尚未绑定不影响普通 bash 或平台诊断。平台配置变化后，已有 Job 的查询、取消和回收继续使用
记录中的原路由。

遇到 `execution_item_backend_mismatch`，用 `task_read` 核对选中工作项的后端，并用 `--list --details`
核对执行器声明。选择正确的工作项或准备匹配的执行器请求。直接交给 `job_start` 的原始命令没有经过验证的后端绑定。
自定义 Python 步骤可用 `--script` 和已配置的 Python `--backend`。缺少输入文件时，在 `--` 前用
`--dependency source=relative/path` 指定目标路径，重新生成请求与摘要。阻塞任务前先核对已有证据和其他可行步骤。

配置平台及继承的软件／存储设置时，阅读[配置说明](references/configuration.zh-CN.md)。
同一任务分散到多个平台时，先阅读[执行计划](references/plans.zh-CN.md)。
站点特定的队列行为见已安装的调度器 Skill（如有）。安装与服务归属由主安装器和普通运维文档说明。
