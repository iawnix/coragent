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
| `session/query(usage)` | 持久化 `pi.usage` 投影 | 同一 usage 投影；缺失或损坏明确返回不可用，不当作 0 |
| runtime、compaction、telemetry、plugins、systemPrompt、模型检查 | 运行时检查 | 这些接口仍需运行时服务，可以打开 Worker |
| 输入、resume、Monitor 写操作 | 执行命令 | 打开 Worker 后执行 |

前五行的查询不主动打开 Worker，可以等待命令已触发的启动或正在完成的休眠。
在线与离线均校验工作区和会话身份。查询执行期间暂时持有 Worker，但不延长执行空闲时间。
显式订阅仍遵循现有规则，阻止在线 Worker 休眠。

离线 `session/read` 返回 `online: false`、`hibernated: true`，不返回 Worker 连接描述。
Health 区分运行时可用性和持久化任务事实；字段语义与存储错误见
[Monitor 契约](../contracts/monitor/README.md)。

`session/create` 和 `session/resume` 成功后持久保存会话 ID。同键重试会读取会话的当前视图与 Host epoch。
会话已休眠时返回休眠状态，已删除时返回 `session_not_found`。通过 `session/attach` 订阅后续更新。

会话浏览器网关向指定 Host 会话转发查询与控制。独立 Research Web 面板通过 `research-memory-provider/1` 读取研究数据。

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
| 不处于 attention_required 或最终回复已提交的 `completing` | 最终回复核验或交付重试 |
| 不处于 attention_required 的 `active` | 任务继续执行 |
| 存在非 attention_required 执行恢复的 waiting 任务 | 恢复输入后再进入作业等待 |
| 未结清的续接 reservation 或匹配的用户恢复尝试（含 `completing`） | 结清已结束的输入，即使恢复标签为 attention_required |
| 已满足的 Job 等待，或缺少匹配的 Job Manager 归属 | 完成等待状态转换，或保留控制器直到唤醒归属完整 |
| 崩溃残留未 checkpoint 的 SQLite WAL（`wal_recovery`） | 由唯一写入者 SessionWorker 打开执行崩溃恢复 |
| 未耗尽初始重试，或尚未解决的可重试初始失败 | 初始恢复，包括尚未创建重试记录的崩溃窗口 |

终态、暂停、阻塞和 attention_required 标签不能覆盖未完成的执行或取消操作。
普通 Job 等待可以在所属 outbox 负责唤醒时休眠；无法读取存储时保留 Worker，不将缺失事实当成空闲。

## 启动时选择性恢复

Host 只扫描当前工作区目录所拥有的会话，以有界并发（默认 4，
`CORAGENT_WORKER_RECOVERY_CONCURRENCY`）读取同一套持久化待办规则，再决定是否打开 Worker。
没有待办的历史会话保持休眠，即使周期性空闲休眠已关闭。列表保留持久化模型和有效消息的
最近活动时间，无需把消息正文加载进 Host 内存。

没有会话内待办的 waiting 任务，还会通过共享 Python 桥检查属于该会话和任务的 Job 记录及
Job Manager 绑定。满足 `any` 或 `all` 的等待需要 Worker 结清，即使相应事件已确认。
未满足的等待，只有每个 Job 都具备匹配的工作区、会话、任务及 `next_run` 绑定才可休眠。
归属缺失时保留控制器，查询失败则明确报告。遇到非正常崩溃残留的未 checkpoint WAL
（`SQLITE_READONLY_RECOVERY`）时，启动选择会将其标记为 `wal_recovery` 并拉起唯一写入者
SessionWorker 恢复，避免崩溃会话被遗弃。启动查询不领取或确认 outbox 事件。

`monitor/health.recovery` 提供 `scanned`、`skipped`、`recovered` 和逐会话失败信息。
缺失或不兼容的存储、断裂的恢复引用都属于失败，不算空闲。检查不会创建或迁移数据库，
也不会通过盲目启动 Worker 重试；修复存储后显式 resume，或重启 Host 重新检查。
需要恢复但 Worker 启动失败时，保留原有重试策略。关闭前会等待检查和休眠读取结束，再关闭共享桥。

## Job 事件准入

`next_run` 投递从 Job Manager claim 到 Pi 准入和首次消费，始终携带不可变的 request ID、
排序后的事件批次和每个事件的 delivery token。在为 `job_manager` 唤醒休眠 Worker 之前，
Host 先通过只读模型检查唤醒资格：任务处于 `paused`、`blocked`、`attention_required`
或 Job 等待尚未满足时，直接延迟唤醒（`pending: true`）而不拉起 Worker，并由 Job Manager
按指数退避重试。

重复 request 复用原有 Pi submission。并发批次会在 Task Controller 准入策略中再次检查，
较早批次尚未消费时，后续批次保持 pending，不会创建第二个模型输入。

首次模型请求前，Worker 重新评估全部事件：暂停抛出 `job_events_paused`，事件全部过期抛出
`job_event_superseded`，token 变化抛出 `job_event_identity_changed`。消费前拒收使
submission 保持 `unanswered` 且 outbox 可重试：过期事件重试返回 `skipped: true`，暂停或
未满足等待返回 `pending: true`，token 变化在重新评估仍有效时按有界重试尝试继续消费。
只有持久化消费证据，或经 Worker 核验的过期事件跳过，Job Manager 才能完成 outbox claim；
`accepted` 或 `pending` 本身都不是投递成功回执，事件准入不会从只读模型直接确认终态 Job 事实。

## Fleet 列表与 usage

`monitor/overview-batch` 支持可选的 `workspace_ids`、任务 `states`、
`include_usage`、`limit` 和不透明游标。所有 `workspace_id` 均按规范工作区标识语法
校验；批量筛选中合法但不存在的 ID 返回空结果，单工作区 RPC 则返回
`workspace_not_found`。结果按稳定的 `workspace_id/session_id` 排序，读取时不会打开
Worker。usage 直接投影持久化 `pi.usage` 文档；脚本和看板可以用
`coragent agent list` 访问同一批量接口。

按状态筛选时，页内无法读取的会话列于 `read_failures`。即使该页仅有读取失败记录，也应继续使用 `next_cursor` 翻页。

## 轻量订阅与验证

Host 客户端可以使用 `monitor/subscribe` 接收轻量 `monitor/change` 提示。
`monitor/subscribe` 返回 `epoch` 与按工作区维护的 `workspace_cursors`
（`{ epoch, workspaces: { [workspace_id]: sequence } }`），每条 `monitor/change`
提示携带对应工作区的单调 `{ epoch, sequence }` 游标和身份字段，客户端按工作区检测
游标跳跃或 `epoch` 变化后重新读取权威概览。订阅只在当前连接内有效，不会阻止 Worker 休眠。

Native 恢复夹具会在测试运行器的私有 evidence 根目录记录冷读、热读、空闲轮询、
启动延迟、Worker 数量和进程树 RSS；这些数据只描述夹具，不代表生产容量承诺。

## 产物收集诊断与孤儿结清

所有收集器返回相同的输出事实，并用声明路径、是否存在、大小和文件 SHA-256
计算稳定的 `output_digest`。字节未变化的重复收集会保持相同身份，字节变化
会生成新身份。缺失输出报告为 `missing`，传输失败报告为 `transport`，无权
访问报告为 `permission`，声明为文件但实际是目录报告为 `output_is_directory`。
传输错误不会删除控制端已有副本；确认远端确实不存在时才会删除过期副本。

当适配器最后一次恢复尝试仍没有 receipt 时，操作员可以结清该 intent：

```text
coragent job settle-orphan --workspace-id reaction-a \
  --job-id job_123 --reason "dispatch owner was retired" --request-id op_456
```

Host 离线时可通过 `--workspace-root /absolute/workspace` 在本机处置，旧参数 `--workspace` 仍表示本地目录。

命令会在执行投影中记录 `dispatch_abandoned_by_operator`、原因、请求身份和
时间戳，退役对应孤儿 monitor，并使后续 `job_status`/`job_reconcile` 幂等返回已结清的
`failed` 状态，同时保留 intent、Monitor binding、事件与 delivery 历史供审计。若
receipt 已存在，或适配器恢复出了远端 receipt，命令会拒绝操作，应该改用
正常的 status/reconcile 流程。

所有验证使用[隔离测试运行器](../tools/test/README.md)，本地测试材料保持私有；生产部署与
真实 Job 结清各自保留验收步骤。
