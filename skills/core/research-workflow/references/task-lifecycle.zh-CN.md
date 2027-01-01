# 任务生命周期

使用最新 `runtime_control` 快照中属于本轮的真实 submission ID；空列表表示本轮没有新用户指令，不得借用旧快照里的 ID。不编造 ID，也不使用研究 `user_*` 引用、引用历史或 Monitor 事件代替用户提交。更新状态时使用最近 `task_read`、`task_begin` 或 `task_update` 返回的 revision 作为 `expected_revision`；相关任务状态变化或版本冲突后刷新，不要在每次普通文件读取前重读无变化的任务状态。除非用户修改范围，后续指令继续属于当前委托。

任务工具返回当前事实，并通过 `read_more` 列出历史及过长字段。用 `task_read(field=..., offset=..., expected_digest=...)` 按 `next_offset` 获取所需详情；字段变化后从头读取该字段。修改范围或评估完成度前读取被省略的要求，普通分析无需遍历审计日志和进度身份历史。模型计划与压缩摘要不是新增的用户约束；纠正没有依据的流程要求，保留原始委托和科学检查。

## 等待与阻塞

Job 运行期间继续独立的已授权工作。遵循 `job_status` 返回的查询间隔；独立工作耗尽后，在同一次更新中登记当前任务的实际 Job 和它们结束后要做什么，再结束本轮：

```json
{"expected_revision":3,"action":"wait","wait":{"job_ids":["<返回的 job_id>"],"mode":"all"},"next_action":"收集已结束的 Job，检查收敛输出与校验指标，再判断该候选是否支持下一步验证计算。"}
```

根据哪些完成事件能够推进下一步，选择 `all` 或 `any`。每次等待必须提供 `next_action`；它与等待条件一起原子保存，替换旧行动。明确写出针对这些 Job 的后续工作、要检查的证据以及要据此作出的决定。Monitor 提供执行事实；唤醒后检查任务、相关 Job 和当前指令。进程结束仍需收集与科学检查。不要反复读取无变化的状态或日志，也不要每次唤醒都发送相同进展。

状态为 `unknown` 的 Job 可能仍在运行。Monitor 会重试暂时失败的查询。缺少回执或长时间无法确认状态时，每次连续异常可中断一次等待以便核查。先用 `job_reconcile` 核对原 Job，再决定后续操作。保留原提交标识，避免重复提交。

缺少结果或方法尚不确定属于待办。宣布研究受阻前，先检查可用输入，选择有界的初步实验。只有没有其它可独立推进的已授权工作时才使用 `action=block`。传入 `block_kind`、说明为何无法继续的具体 `reason`，以及解除阻塞所需的 `resume_when`。`execution_failure`、`budget_exhausted`、`scientific_dead_end` 和 `resource_unavailable` 必须带 `evidence_refs`。`missing_user_input` 仅适用于现有来源无法提供的必要信息，不适用于可选偏好或未完成分析。

对 `scientific_dead_end` 阻塞或 `search_exhausted` 部分交付，必须在 `task_update` 顶层提供 `search_review`。在 `attempts` 里按独立假设归并重试，每项填写 `hypothesis`、`finding`、`evidence_ref`。该引用须为相应阻塞或停止依据的 `evidence_refs` 中的固定 Result 或 Artifact。在 `alternatives` 说明替代方案及排除理由，在 `budget` 说明剩余额度或未规定额度。用 `viable_routes` 列出预算内可执行的授权方案。仍有可行方案时先修订计划。只有确实没有时才传空数组。无需用光预算。若实际限制已用尽，应以证据支持 `budget_exhausted`。

候选失败只是局部证据。先分类并保留结果，在委托仍授权时追加独立计算项。只有独立搜索空间或明确预算确实耗尽时，才能使用 `scientific_dead_end`。单个猜想失败、依赖链无效或遗漏已提交的计划项都不足以构成该阻塞类型。

一个候选失败不等于整个委托受阻。无进展轮数提示重新评估方法，不是固定停止阈值。新用户指令解决阻塞时，用 `refine` 引用真实 `source_submission_ids`；`progress` 本身不恢复阻塞任务。

## 用户暂停、恢复与取消

确认执行情况前，先持久化当前真实用户指令：

```json
{"expected_revision":3,"action":"apply_user_control","control":"pause","source_submission_ids":["<真实 submission ID>"]}
```

- `pause` 保留已有 Job。若用户同时要求取消部分 Job，再对它们调用 `job_cancel`。
- `cancel` 必须明确 Job 策略：停止运行中的计算用 `jobs=cancel`，用户要求保留计算用 `jobs=keep`。检查返回的取消回执。
- `resume` 必须来自新的真实用户指令。读取任务、内部续接和 Monitor 事件都不是授权。恢复部分交付任务时，历史保留原来的验收结果。

取消 Job 或关闭 Node 不会自动停止任务。确认持久化的任务状态和要求取消的 Job 后，才能声称工作停止；取消待处理或未知时如实说明。写入停止状态后，只进行只读核实、用户要求的 Job 取消和最终确认。取消无需完成评估，也不代表研究成功。迟到事件不能恢复已停止工作。

## 执行与交付恢复

`execution_recovery` 单独记录 Agent 执行故障，与科学阻塞分开。决定下一步前检查恢复状态和已有 Job/交付回执。核实已完成或不确定的外部工作；不能因运行或 Memory 更新失败而重复执行。说明需要处理的执行故障；新指令解决问题时可用 `refine`，用户也可通过 Monitor 显式恢复。

最终回复恢复沿用已保存的完成证据和回执。只做只读核实与最终回复，不启动新计算或重复发送外部消息。如果完成证据失效且控制器将任务返回活跃状态，按[验收流程](acceptance.zh-CN.md)重新评估受影响条件。

## 登记进展与关联研究

运行时通过现有工具观察已发布证据和当前任务 Job 里程碑，不必把研究 note 或 Result 再抄成任务进展。改变下一项行动或明确记录采用的固定 Result/Artifact、当前任务 Job 时，使用 `task_update action=progress`。下一次具体行动只维护在 Task 的 `next_action` 中；Node 的 `plan` 描述研究策略，选定的当前判断记录已有发现、未解决问题和证据。解释结果、改变路线、进入等待或准备交付时，更新当前判断并保留仍然有效的限制。笔记本身不是实质科学进展，收集回执不能直接充当任务进展引用。`progress` 不恢复暂停或阻塞任务。需要新要求或解除阻塞时，`refine` 引用实际新用户提交。

用 `action=set_research` 设置任务入口和焦点，完整提供 `entry_node_ids` 与 `focus_node_ids`；数组整体替换，空数组清空相应列表。研究关系与问题拆分见 research-memory。始终使用 Task 的当前 revision；Node revision 属于另一个对象。完成与部分交付见[验收说明](acceptance.zh-CN.md)，执行目标纠错见[目标选择](execution-targets.zh-CN.md)。
