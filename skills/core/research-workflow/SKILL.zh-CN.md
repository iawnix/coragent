---
name: research-workflow
description: 开始或恢复持续研究任务、选择执行目标、管理 Job 等待与用户控制，并评估完整或部分交付。
---

# 研究工作流

[English version](SKILL.md)

持续研究开始或恢复、变更执行目的地、等待、处理用户控制或准备交付前使用本 Skill。它负责任务状态和执行协调；领域 Skill 负责科学方法与检查。普通问答无需登记任务。

## 开始与恢复

1. 检查最新的 `runtime_control` 快照；旧快照及其中的提交 ID 是历史记录，不构成新授权。通过 `task_read` 恢复已有任务的完整要求、状态和下一步。`continuation_truncated` 为 true 时，行动前必须完整读取。上下文记录可能过期，不能构成新授权。
2. 仅在没有未结束任务时通过 `task_begin` 登记新委托，传入真实用户 submission ID、覆盖全部交付物的 objective/criteria 和第一项具体 `next_action`。科学假设和计划属于对应 Node。普通研究省略 execution 字段，不要求配置计算平台。已明确需要计算时，读取[执行目标选择](references/execution-targets.zh-CN.md)并绑定所需位置。用户要求与研究假设、可选诊断分开记录。
3. 后续请求沿用当前任务。新增用户要求使用 `refine`；误读执行指令时，按执行参考中的流程纠错。读取任务或写入进展不会恢复暂停或阻塞的工作。
4. 先读取任务的研究入口和焦点，恢复相关已有 Node，必要时搜索历史研究。只有新的研究目标需要独立持续调查和判断时才新建 Node；计算步骤、调参数或换平台不需要另建 Node。尚未绑定时，首次 `research_create` 自动提供初始绑定；后续创建应明确关系，并用 `task_update action=set_research` 选择入口与焦点。记录与关系使用 [research-memory Skill](../research-memory/SKILL.zh-CN.md)，随后选择适用的领域 Skill。

## 执行与记录

常规受管计算速查链路：`job_platforms` → `task_begin`（绑定执行目标）→ `research_create`（或先用 `research_search` / `research_read` 复用已有 Node）→ 通过 `executors --output` 准备并直接核对返回的 `summary`（除非排查报错，无需额外一轮读取完整请求 JSON）→ `job_start` → `job_status` / `task_update action=wait` → `job_collect` → `artifact_read` → `research_result`。基于已收集 Artifact 的轻量确定性算术、单位换算或表格汇总，可直接本地完成并用 `artifact_create` 存证，无需单独提交调度器 Job；科学计算与已注册验证器仍必须通过受管 Job 执行。

准备、提交、收集与文件位置的完整规则见 [Job 与材料工作流](references/jobs-and-artifacts.zh-CN.md)。未绑定任务首次计算前，按[执行目标选择](references/execution-targets.zh-CN.md)使用 `task_update action=bind_execution`。控制辅助程序使用 `CORAGENT_PYTHON`；科学准备使用 `CORAGENT_JOB_CONFIG`，并继承任务固定目标。不要把科学依赖安装到控制环境。

文件准备放在返回的 Node `work_dir` 或 `research/work`，报告放在 `reports/`。研究 Job 关联目标 `node_id`。发布结论前检查原始输出和领域科学判据。研究问题的拆分与结论记录遵循 research-memory。

科学发现按用途写为 note 或 Result，不再重复抄成任务进展说明。使用 `set_execution_plan` 时，对中间准备/初筛项显式声明 `acceptance.mode="artifact_integrity"`，把必须发布 `Result` 的 `scientific_result` 门禁留给关键验证与结论节点。运行时通过现有工具追踪已发布证据和 Job 里程碑；改变任务下一步或明确记录采用的证据时使用 `task_update progress`，等待、阻塞和用户控制仍需对应任务动作。计划、笔记和新建 Node 不算实质科学进展。不确定提交重试前检查回执。Job 运行期间继续可独立推进的工作。

单个候选计算失败只是局部证据，不代表整个委托结束。先分类失败原因，更新 Node 计划，再用
`set_execution_plan` 追加独立的计算项。计划修订时，运行时会自动保留已提交和已完成的旧项，
不需要模型重复抄写整份计划。执行计划仍有运行中、待收集或可执行的工作时，不能使用
`scientific_dead_end`。只有独立路线或明确的搜索预算确实耗尽，并且有对应证据时，才使用这个阻塞类型。

对 `scientific_dead_end` 阻塞或 `search_exhausted` 部分交付，必须在 `task_update` 顶层提供 `search_review`。在 `attempts` 里按独立假设归并重试，每项填写 `hypothesis`、`finding`、`evidence_ref`。该引用须为相应阻塞或停止依据的 `evidence_refs` 中的固定 Result 或 Artifact。在 `alternatives` 说明替代方案及排除理由，在 `budget` 说明剩余额度或未规定额度。用 `viable_routes` 列出预算内可执行的授权方案。仍有可行方案时先修订计划。只有确实没有时才传空数组。无需用光预算。若实际限制已用尽，应以证据支持 `budget_exhausted`。

未提交项在预检中失效时，将诊断保存为 Result 或 Artifact。用 `set_execution_plan` 修订计划，仅省略失效的草案，保留其他待办并更新依赖。为省略项填写 `execution_plan.withdrawal` 的 `reason` 和 `evidence_ref`。没有剩余草案时可带该证据传 `items: []`。已提交项自动保留。禁止用重复计算或占位作业清空计划。撤回草案本身不能证明搜索已穷尽。

## 等待、控制与恢复

等待 Job、遇到阻塞、处理用户暂停/恢复/取消或恢复失败运行时，读取[任务生命周期](references/task-lifecycle.zh-CN.md)，区分任务控制、Job 控制与执行恢复。遵循返回的查询间隔；没有独立工作时，在同一次 `task_update` 中登记等待和必填的具体 `next_action`，再结束本轮，交由 Monitor 唤醒。该行动明确如何检查和使用本次等待的结果，替换之前的步骤。

## 验收与交付

申请完成前读取[任务验收与交付](references/acceptance.zh-CN.md)。以固定证据逐项评估当前条件；完整与部分交付有不同要求。报告或失败候选不能代替用户要求的工作。使用适用的领域 Skill 组装交付物。已获授权的外部消息投递使用已安装的投递 Skill（如有），并保留回执。

通过 [Skill 资源](references/skills.zh-CN.md)定位已安装能力。参数与前置条件以可调用工具 schema 为准。
