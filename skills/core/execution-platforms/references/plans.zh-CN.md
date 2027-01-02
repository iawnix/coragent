# 多平台任务执行

同一个研究 Task 包含多个工作项，每个 Job 固定一个平台与入口。这不表示把一个紧耦合 MPI
进程自动拆到互不相通的集群。

## 内容

- [位置与派发](#位置与派发)
- [工作项验收](#工作项验收)
- [重试与容量](#重试与容量)

## 位置与派发

未绑定的 Task 实际需要计算时，通过 `task_update action=bind_execution` 指定默认位置和明确允许的位置：

```json
{
  "action": "bind_execution",
  "expected_revision": 1,
  "execution_target": {"platform": "compute-a", "scheduler_entry": "pool"},
  "execution_intent": {"source_submission_id": "1", "source_text": "在 compute-a 用 pool"},
  "execution_policy": {
    "placements": [
      {"target": {"platform": "compute-a", "scheduler_entry": "pool"},
       "intent": {"source_submission_id": "1", "source_text": "在 compute-a 用 pool"}},
      {"target": {"platform": "cluster-b", "scheduler_entry": "main"},
       "intent": {"source_submission_id": "1", "source_text": "在 cluster-b 用 main"}}
    ],
    "max_in_flight": 4,
    "max_attempts": null,
    "max_retries_per_work": null
  }
}
```

修订号替换为当前 Task 的实际版本，来源必须引用该任务用户提交中实际存在的原文，
默认位置必须包含在允许位置中，不能虚构授权。已明确需要计算时，task_begin 也可接收相同的
execution 字段；普通研究任务创建时省略这些字段。

通过 task_update action=set_execution_plan 设置 execution_plan.items。每项必填 id、work_id
和 resources（cpus、memory_mb），可选 target、depends_on、input_artifact_ids、acceptance。
depends_on 引用工作项 ID，不能有循环或不存在的依赖。省略 target 使用策略默认位置。
计划修订不能修改或移除已提交、已完成的项。
未绑定任务的首次 set_execution_plan 可同时传入 execution_target、execution_intent、execution_policy，
将绑定与计划一起保存；省略时在用户原始要求约束下解析配置默认位置。计划失败不会留下半完成绑定。
已绑定任务沿用已有策略；需要变更时，在建计划前先用 refine 和新用户来源修改。已有计划固定其位置策略，但数值限额仍可通过 `set_execution_limits` 调整。

使用 task_update action=select_execution_item 和 execution_item_id 选择可执行项。
准备命令会获得可信 CORAGENT_TASK_EXECUTION 上下文，普通 bash 仍在本机执行。
使用该项的工作身份、输入 Artifact 和资源准备，原样提交请求。
运行时检查这些约束及显式配置的并发、累计 Job 数和同一工作项重试限制；unknown Job 仍占名额。

通过 task_read 的 execution_progress 查看 ready／blocked 项及其 Job 状态。
在预算内推进独立可执行项；剩余工作都等待 Job 时使用现有任务等待流程。
提交结果不明时用 job_reconcile 核对原 Job，不能换请求 ID 再提交。

未提交项在预检中失效时，将诊断保存为 Result 或 Artifact。用 `set_execution_plan` 修订计划，仅省略失效的草案，保留其他待办并更新依赖。为省略项填写 `execution_plan.withdrawal` 的 `reason` 和 `evidence_ref`。没有剩余草案时可带该证据传 `items: []`。已提交项自动保留。禁止用重复计算或占位作业清空计划。撤回草案本身不能证明搜索已穷尽。

## 工作项验收

设置计划时，在各项的 `acceptance` 中声明依赖交接验收方式。新项默认 `scientific_result`，
修订已有项时省略则保留原方式。对格式转换等操作步骤，以及**只为下一步提供输入、尚不构成独立可引用科学结论的中间准备/探索/初筛计算**，
应显式声明 `{"mode":"artifact_integrity","reason":"将固定准备/初筛产物交接给下一步，不作独立科学结论。"}`，
避免为了通过默认门禁而批量制造无价值的 `Result` 污染 Research Memory；将 `scientific_result` 留给关键验证、表征或阶段结论节点。
仅在固定的已收集产物足以支撑下一步时选择该方式；科学结论仍需领域检查。
工作项提交或完成后，验收方式及理由不能修改。
缺少 `acceptance` 的已持久化工作项直接拒绝；新建默认值不用于修复旧计划。

执行成功并收集输出后，以 `task_update action=complete_execution_item` 提交
`execution_item_id`、`artifact_ids` 和 `evidence_refs`：

- `scientific_result`：发布当前科学验证 Result，并列入 `evidence_refs`；Result 的
  `inputs` 或 `evidence_refs` 必须引用每个交接 Artifact。
- `artifact_integrity`：将每个交接 Artifact 本身列入 `evidence_refs`，无需科学 Result。
  Core 核验成功且收集完成的 Job 所属产物是否可读取、具有固定摘要，不证明语义或科学正确性。

两种方式都拒绝失败、未收集完成、有执行冲突的 Job，以及不属于该项收集结果的 Artifact。
`task_read` 显示选定方式及完成记录中的 Job、证据身份。后继上下文要求交接 Artifact 作为输入，
准备器将核验后的内容暂存到 `inputs/artifacts/<artifact_id>/payload`。
收集或传输失败只需重试收集，不重跑执行。仅有退出码成功不能放行依赖。
工作项完成不等于 Task 完成，也不放宽最终各项条件的评估。

仅向解析步骤传递原始日志时，可用 `artifact_integrity` 验收文件交接。科学评估保留 `scientific_result`。

Job 执行成功、收集完整但未通过科学判据时，发布引用被评估文件的当前 Result。使用 `task_update action=reject_execution_item`，提供 `execution_item_id`、`artifact_ids`、含该 Result 的 `evidence_refs` 和 `reason`。该次收集的评估记为 `rejected`，依赖项仍被阻塞。回执变化后须重新审核。纠正或再次审核时，最近一次拒绝后发布的 Result 必须共同引用全部交接文件。更早的 Result 可作为背景。用 `task_read` 的 `field="audit"` 查看历史决定。收集和解析问题应先分别处理，再判断科学结果。

## 重试与容量

暂停停止新派发；取消区分保留 Job 和请求终止 Job。计划修订保留已提交工作和证据。
确认 failed／timed_out／cancelled 的工作项沿用 item/work_id，以新请求身份重试，只消耗该工作的重试额度。
不能通过重命名工作绕过重试限制；相同计算仍须遵守 job_start repeat 的前驱、原因与预算合同。
已准备文件／引用通过 repeat 指定确认终态的前驱，由运行时派生稳定尝试身份，保留原文件与 work_id；
重复同一声明复用该次 Job。

可选自动放置使用 execution_policy.automatic_placement=true，工作项提供 backend 和 candidates，
不同时提供 target。所有候选必须属于固定策略，且软件绑定存在、CPU／内存空闲量已知并足够。
选择排除暂停／过期观测，并计入本次计划先前放置的资源，记录 placement_reason；准备时继续验证软件。
不报告实时资源池或逐节点可用量的调度器不能据此自动放置；报告实时资源池或逐节点 CPU/内存/GPU 可用量的调度适配器支持自动放置。
未报告实时可用量的入口仍可显式选择。max_in_flight 约束工作区内的提交，跨工作区共享资源仍由底层调度器或队列池统一管理。

任务限额默认均为 null，不额外限制任务。示例明确选择并发 4 个 Job。max_attempts 是旧字段名，
表示包含成功计算在内的累计 Job 数，与 max_retries_per_work 独立；重试限额 0 只允许首次执行。
旧任务已有数值限制保留，task_read.execution_usage 展示当前限制和用量。并发占满返回占位 Job ID，
不创建新 Job；继续独立工作或用 mode=any 等待本任务已有 Job，再恢复同一请求。未知／冲突状态先核实。

已有计划只固定位置策略，数值限额可引用用户新指令正式调整，示例中的版本和来源必须换成真实值：

```json
{
  "action": "set_execution_limits",
  "expected_revision": 4,
  "source_submission_ids": ["2"],
  "reason": "用户要求移除累计 Job 数限制",
  "execution_limits": {"max_attempts": null}
}
```

省略的限额保持原值。调整保留 Job、产物、计划定义和位置，审计记录前后数值与来源，
并恢复 budget_exhausted 阻塞；其它阻塞和暂停不会被解除，无需新建任务或手工修改记录。
