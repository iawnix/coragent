# Host 查询与会话生命周期

[English](CONTROL_PLANE.md) | 简体中文

控制面首批交付覆盖共享查询投影和空闲休眠。SessionWorker 仍是会话 SQLite 的唯一写入者，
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

## 后续交付门槛

启动仍采用现有的有界 Worker 恢复扫描。选择性恢复须先覆盖 waiting/outbox 归属、回复结束但
尚未提交终态、取消执行到一半、初始失败尚未建立恢复记录等场景，并复用持久化待办规则，
不能只按任务状态筛选。

事件准入改造须先验证持久化批次身份、消费证据、恢复与重试、并发变化，才允许不经 Worker
永久确认终态事件。之后扩展批量过滤、CLI list、usage 和轻量订阅。资源预算分别测量冷读、
缓存命中、空闲轮询，并区分常驻 Job Manager 和 SessionWorker。

孤儿结清与目录输出另行修复。结清必须建立远端隔离或明确的人工审计依据，保留所有权及
outbox 历史，定义幂等以及后续 status/reconcile 语义。输出诊断须统一 shared、local、SSH
收集链路，并明确是否支持重新收集已有产物。

所有验证使用[隔离测试运行器](../tools/test/README.md)，本地测试材料保持私有；生产部署与
真实 Job 结清各自保留验收步骤。
