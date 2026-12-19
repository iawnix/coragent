# Host 查询与会话生命周期

[English](CONTROL_PLANE.md) | 简体中文

控制面阶段 0–4 覆盖共享查询投影、空闲休眠、选择性启动恢复和持久 Job 事件准入。SessionWorker 仍是会话 SQLite 的唯一写入者，
Python 仍负责工作区事务；Host 不建立第二套可写任务库。

## 查询契约

| 接口 | Worker 在线 | 会话休眠 |
| --- | --- | --- |
| Monitor 查询及批量概览 | 共享查询逻辑使用 Worker 读取端口 | 同一查询逻辑使用只读 SQLite 与共享 Python 端口 |
| `input/status` | 查询 Pi 提交记录 | 读取同一持久记录，复用回执投影 |
| `session/read`、`session/attach`、`session/query(view)` | 当前 Pi 视图 | 落盘 Pi 视图、有效消息历史和最新结果 |
| `session/query(messages)` | 有效消息分页 | 同样的压缩 head 选择与分页 |
| `session/query(research)` | 会话范围研究查询 | 同一查询服务使用持久化任务范围 |
| runtime、compaction、telemetry、plugins、systemPrompt、模型检查 | 运行时检查 | 这些接口仍需运行时服务，可以打开 Worker |
| 输入、resume、Monitor 写操作 | 执行命令 | 打开 Worker 后执行 |

前五行的查询不主动打开 Worker，可以等待命令已触发的启动或正在完成的休眠。
在线与离线均校验工作区和会话身份。查询执行期间暂时持有 Worker，但不延长执行空闲时间。
显式订阅仍遵循现有规则，阻止在线 Worker 休眠。

离线 `session/read` 返回 `online: false`、`hibernated: true`，不返回 Worker 连接描述。
Health 区分运行时可用性和持久化任务事实；字段语义与存储错误见
[Monitor 契约](../contracts/monitor/README.md)。

## 存储与缓存

读取器支持固定 Pi 1.4 的 schema 2 和根会话 ID 1，索引字符串遵循 Pi 的 JSON 编码。
文档选择当前未退休实例、最新 base 及后续 delta，使用 Pi 自身的 delta 应用函数。
已知文档版本必须匹配，不自动迁移或猜测字段。一次投影所需 SQLite 事实来自同一短只读事务；
事务关闭后再执行 Python 查询，概览不声称跨数据库原子一致。

仅缓存解码文档，最多 512 项、序列化值合计 16 MiB。键包含提交序列和实际修订内容摘要，
数据库替换、WAL 复用或 checkpoint 不会复用错误内容。命中缓存仍读取 SQLite，不承诺未经
测量的零 IO 延迟。该缓存不保留消息历史和工具结果。Job、Research 使用 Host 已有目录桥的
Python 查询通道，不按会话序列或顶层目录 mtime 缓存。

## 持久化待办与休眠

通过现有空闲、订阅、任务状态和在途请求检查后，Host 读取持久化待办，并在关闭前重新检查
Worker 序列。下列事实要求继续保留 Worker：

| 持久化事实 | 保留的职责 |
| --- | --- |
| 在途 run、queued/placed 输入提交或非终态 Pi Task | Pi 执行和恢复 |
| 待消费用户输入或 steering | 输入消费 |
| `job_cancellations` 或 `cancellation_tasks` | 作业取消收尾，包括历史已取消任务 |
| 不处于 attention_required 的 `completing` | 最终回复核验或交付重试 |
| 不处于 attention_required 的 `active` | 任务继续执行 |
| 存在非 attention_required 执行恢复的 waiting 任务 | 恢复输入后再进入作业等待 |
| 未耗尽初始重试，或尚未解决的可重试初始失败 | 初始恢复，包括尚未创建重试记录的崩溃窗口 |

终态、暂停、阻塞和 attention_required 标签不能覆盖未完成的执行或取消操作。
普通 Job 等待可以在所属 outbox 负责唤醒时休眠；无法读取存储时保留 Worker，不将缺失事实当成空闲。

## Job 事件准入

`next_run` 投递从 Job Manager claim 到 Pi 准入和首次消费，始终携带不可变的 request ID、
排序后的事件批次和每个事件的 delivery token。重复 request 复用原有 Pi submission。
并发批次会在 Task Controller 准入策略中再次检查，较早批次尚未消费时，后续批次保持 pending，
不会创建第二个模型输入。

首次模型请求前，Worker 重新评估全部事件，并逐项比较 token 与准入证据。事件发生变化或已被
取代时，submission 保持 unanswered，outbox 可重试。暂停、取消、任务替换和 Job 等待未完成时，
都保持相同的 pending 结果。只有持久化消费证据，或明确记录事件已过期并跳过，Job Manager 才能
完成 outbox claim；`accepted` 或 `pending` 本身都不是投递成功回执。重试消费可以清理过时的
Task 事件指针，但不会重放已经消费的模型请求。

测试覆盖重复和并发批次、token 变化、评估期间暂停、消费中断、后继恢复、部分批次和 Host 返回
uncertain。事件准入不会从只读模型直接确认终态 Job 事实。

## 后续交付门槛

之后扩展批量过滤、CLI list、usage 和轻量订阅。资源预算分别测量冷读、缓存命中、空闲轮询，
并区分常驻 Job Manager 和 SessionWorker。

孤儿结清与目录输出另行修复。结清必须建立远端隔离或明确的人工审计依据，保留所有权及
outbox 历史，定义幂等以及后续 status/reconcile 语义。输出诊断须统一 shared、local、SSH
收集链路，并明确是否支持重新收集已有产物。

当适配器最后一次恢复尝试仍没有 receipt 时，操作员可以结清该 intent：

```text
coragent job settle-orphan --workspace /absolute/workspace \
  --job-id job_123 --reason "dispatch owner was retired" --request-id op_456
```

命令会在执行投影中记录 `dispatch_abandoned_by_operator`、原因、请求身份和
时间戳，同时保留 intent、Monitor binding、事件与 delivery 历史供审计。若
receipt 已存在，或适配器恢复出了远端 receipt，命令会拒绝操作，应该改用
正常的 status/reconcile 流程。

所有验证使用[隔离测试运行器](../tools/test/README.md)，本地测试材料保持私有；生产部署与
真实 Job 结清各自保留验收步骤。
