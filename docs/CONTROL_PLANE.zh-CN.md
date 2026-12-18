# Host 查询与会话生命周期

[English](CONTROL_PLANE.md) | 简体中文

控制面阶段 0–3 覆盖共享查询投影、空闲休眠和启动时选择性恢复。SessionWorker 仍是会话 SQLite 的唯一写入者，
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
| 未结清的续接 reservation 或匹配的用户恢复尝试 | 结清已结束的输入，即使恢复标签为 attention_required |
| 已满足的 Job 等待，或缺少匹配的 Job Manager 归属 | 完成等待状态转换，或保留控制器直到唤醒归属完整 |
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
归属缺失时保留控制器，查询失败则明确报告。启动查询不领取或确认 outbox 事件；Job Manager
仍通过正常 Worker 准入投递，直至取得消费证据。

`monitor/health.recovery` 提供 `scanned`、`skipped`、`recovered` 和逐会话失败信息。
缺失或不兼容的存储、断裂的恢复引用都属于失败，不算空闲。检查不会创建或迁移数据库，
也不会通过盲目启动 Worker 重试；修复存储后显式 resume，或重启 Host 重新检查。
需要恢复但 Worker 启动失败时，保留原有重试策略。关闭前会等待检查和休眠读取结束，再关闭共享桥。

确定性验收覆盖 37 个休眠会话与 2 个恢复会话混合启动、带真实验收证据的回复结束但终态未提交、
取消发现未完成、初始失败尚未建立重试记录、等待归属以及重启后的 outbox 投递。
混合会话测试在本地记录启动时间和 Host 进程树 RSS；这些是测试场景观测，不是生产容量保证。

## 后续交付门槛

事件准入改造须先验证持久化批次身份、消费证据、恢复与重试、并发变化，才允许不经 Worker
永久确认终态事件。之后扩展批量过滤、CLI list、usage 和轻量订阅。资源预算分别测量冷读、
缓存命中、空闲轮询，并区分常驻 Job Manager 和 SessionWorker。

孤儿结清与目录输出另行修复。结清必须建立远端隔离或明确的人工审计依据，保留所有权及
outbox 历史，定义幂等以及后续 status/reconcile 语义。输出诊断须统一 shared、local、SSH
收集链路，并明确是否支持重新收集已有产物。

所有验证使用[隔离测试运行器](../tools/test/README.md)，本地测试材料保持私有；生产部署与
真实 Job 结清各自保留验收步骤。
