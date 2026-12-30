# 运行时策略

容量、等待期限和恢复策略由安装环境配置；无效值明确报错，不会静默改回默认值。
前台启动可直接设置环境变量。托管服务须在安装配置的 `service.pass_environment` 中列出
变量名，并在 systemd 管理器环境中设置值（用户服务可用
`systemctl --user set-environment 变量名=值`），重新生成服务配置并重启后生效。下表数字为默认值，
不是任务配额；毫秒参数最大 2147483647 来自 Node 定时器范围。

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CORAGENT_JOB_CONCURRENCY` | 可用 CPU 数，默认取 4–32 | 同时执行的观测请求数；可显式设为更大值 |
| `CORAGENT_JOB_ENDPOINT_CONCURRENCY` | 同全局并发 | 一个持久化执行端点允许的并发请求数 |
| `CORAGENT_JOB_BATCH_SIZE` | 64 | 每批 1–256 个 Job；受批量协议约束，剩余 Job 排队 |
| `CORAGENT_JOB_INVENTORY_CONCURRENCY` | 4 | 工作区发现、投递清单和健康记录并发 |
| `CORAGENT_JOB_DELIVERY_CONCURRENCY` | 4 | 唤醒投递并发，独立于观测 |
| `CORAGENT_JOB_POLL_INTERVAL_MS` | 未设置 | 默认自适应轮询，每 5000 毫秒刷新清单。显式设置后两者使用相同的固定间隔 |
| `CORAGENT_JOB_SSH_CONTROL_DIR` | 未设置 | 启用 OpenSSH 连接复用的私有目录 |
| `CORAGENT_JOB_OBSERVATION_TIMEOUT_SECONDS` | 0 | 0 继承平台命令期限，不再额外套 30 秒；正数限制一批观测 |
| `CORAGENT_JOB_BACKOFF_MAX_MS` | 300000 | 失败观测的指数退避上限，实际不短于轮询间隔 |
| `CORAGENT_WORKER_RECOVERY_CONCURRENCY` | 4 | Host 启动时恢复会话的并发数 |
| `CORAGENT_WORKER_IDLE_HIBERNATE_MS` | 120000 | 空闲/终态 SessionWorker 自动休眠等待时间；0 表示禁用休眠 |
| `CORAGENT_MAX_ACTIVE_WORKERS` | 16 | 在线 SessionWorker 软上限；达上限时优先按 LRU 休眠空闲 Worker，全忙时对后台唤醒返回 `busy` 背压（0 表示不限制） |
| `CORAGENT_WORKER_RESTART_MAX_ATTEMPTS` | 0 | 0 持续重试；正数明确限制恢复尝试次数 |
| `CORAGENT_WORKER_RESTART_MAX_DELAY_MS` | 60000 | 从 250 ms 开始指数退避，稳定运行 60 秒重置计数 |
| `CORAGENT_WORKER_REQUEST_TIMEOUT_MS` | 60000 | Host 等待 Worker RPC 的期限 |
| `CORAGENT_WORKER_STARTUP_TIMEOUT_MS` | 60000 | 单次 Worker 启动期限 |
| `CORAGENT_BRIDGE_IDLE_MS` | 120000 | 空闲 Python 运行时桥接进程回收时间；0 表示禁用回收 |
| `CORAGENT_MAX_CONCURRENT_MODEL_TURNS` | 4 | Host 级跨会话并发模型 HTTP 请求上限；0 表示不限制 |
| `CORAGENT_PROVIDER_COOLDOWN_BASE_MS` | 5000 | 遇到瞬态限流/过载后按 Provider 共享冷却的起始退避 |
| `CORAGENT_PROVIDER_COOLDOWN_MAX_MS` | 120000 | 按 Provider 共享冷却退避上限 |
| `CORAGENT_MCP_CONNECT_TIMEOUT_MS` | 15000 | MCP 连接和工具发现期限 |
| `CORAGENT_MCP_CALL_TIMEOUT_MS` | 60000 | MCP 调用等待期限 |

Job Monitor 按工作区轮转，按包含适配器和配置版本的持久化路由分组。
同一 Job 不会重叠查询；一批占一个请求槽位。慢端点占用自己的请求槽位，失败退避，
其它端点仍可推进。Qrun 可在一个请求中查询多个 Job；旧适配器在该批内逐条查询，
因此吞吐量仍受适配器能力、网络延迟和本机资源约束。并发数不代表计算任务配额。

### 后台作业检查

后台进程从首次观察到运行状态开始计时，状态变化或进程重启后重新计时。
手动查询立即执行。后台在下一次刷新清单时识别本地取消回执。

| 观测状态 | 本地 | SSH |
| --- | ---: | ---: |
| 已创建、已提交或正在取消 | 2 秒 | 3 秒 |
| 排队或挂起 | 5 秒 | 30 秒 |
| 运行不足 1 分钟 | 5 秒 | 10 秒 |
| 运行满 1 分钟至不足 10 分钟 | 5 秒 | 30 秒 |
| 运行满 10 分钟至不足 60 分钟 | 10 秒 | 60 秒 |
| 运行满 60 分钟 | 15 秒 | 120 秒 |

表中数值为成功查询后的等待时间。发现作业结束可能需要一个轮询周期加上传输和调度时间。
设置 `CORAGENT_JOB_POLL_INTERVAL_MS=5000` 可固定为 5 秒。健康记录中的
`adaptive_polling` 表示是否启用自适应轮询。

OpenSSH 默认沿用站点配置。若希望作业探测、命令和 rsync 复用连接，可将
`CORAGENT_JOB_SSH_CONTROL_DIR` 设为服务用户拥有、权限为 0700 的已有目录。
使用简短、无符号链接的绝对路径，服务进程必须能在目录中写入和查找文件。
由 systemd 托管时，用户服务建议使用 `/run/user/<uid>/coragent`（将 `<uid>` 替换为
服务用户的数字 UID），系统服务建议使用 `/run/coragent`。在 `ProtectSystem=strict`
下，若自定义目录位于可写范围之外，需通过 systemd 补充配置中的 `ReadWritePaths=`
为该目录授予写权限。

启用后作业连接使用
`ControlMaster=auto` 和 `ControlPersist=180`，按主机别名、SSH 配置路径和
OpenSSH 连接身份区分套接字。更换凭据或 SSH 策略后，应等旧连接空闲过期再验证新配置。

Host 状态目录的 `job-manager-health.json` 中，`policy` 显示实际配置，
`scheduling` 显示运行请求/Job、到期排队数量、退避数量、最长排队等待、
距上次成功观测的最长时间、最近请求延迟和完成/错误计数。指标在健康发布周期更新，
完成计数包含成功和失败的观测尝试。

启用自适应轮询时，长期运行的 SSH 作业即使正常，`scheduling.oldest_observation_age_ms`
也可达到 120,000 毫秒。每次成功检查都会更新 `last_successful_observation`。
存在活跃作业时，只有所有活跃作业都已成功检查且观测错误已清除，
`last_successful_poll` 才会更新，因此它的更新频率受最慢的作业影响。

Host 幂等回执不再按 256 条或 24 小时自动删除。执行前记录 pending，
成功后记录 completed，写入和重命名均同步到磁盘。未知错误、崩溃或成功后回执写入失败，
保留不确定状态；同键重试返回 `request_uncertain`，应先检查实际状态。
只有显式证明未执行的错误或明确 retryable 结果允许重试。
已经被旧版本删除的回执无法恢复。记录会随使用增长，不应将它们当普通缓存清理。

RPC 超时仅结束等待，不能证明工作已取消。Agent CLI 错误携带委托 handle，
应使用同一身份查询状态；不要换新请求 ID 盲目重发。MCP 调用失败后，
外部写操作仍标记 unknown，禁止自动重放。进程工具的执行期限由
`timeout_seconds` 指定，默认 60 秒，可设置 1–2147483 秒；其取消会终止自有进程组，
但已经产生的外部副作用仍可能存在。

需要跨连接/进程存活的长计算应通过现有 Job 生命周期提交、查询、收集和显式取消。
普通 MCP/进程工具没有因此变成持久化异步 Job；增大等待时间也不提供恢复能力。
Worker 自动恢复只重新打开现有会话，不创建替代任务；不会把恢复动作当作显式恢复已暂停任务。
删除会话或关闭 Host 会停止自动恢复。本次策略调整不包含 Colab 适配器。

## 插件连接、校验与结果策略

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CORAGENT_MCP_RECONNECT_DELAY_MS` | 1000 | 连接失败后再次连接的最短间隔；0 表示允许立即重连 |
| `CORAGENT_PLUGIN_RESOLVER_TIMEOUT_MS` | 30000 | 常驻 Python 解析器单次请求期限 |
| `CORAGENT_PLUGIN_RESOLVER_IDLE_MS` | 30000 | 空闲 Python 解析器自动回收时间；0 表示禁用回收 |
| `CORAGENT_PLUGIN_VERIFY_TTL_MS` | 60000 | 不可变版本校验复用的最长时间；0 表示每次重新计算摘要 |
| `CORAGENT_PLUGIN_INLINE_MAX_BYTES` | 65536 | 插件结果内联阈值，最小 4096 字节 |
| `CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES` | 67108864 | Process/MCP 传输及序列化结果上限 |

Process、MCP 和 Durable 使用同一结果存储边界。超过内联阈值的完整标准化结果
写入工作区私有受管 JSON Artifact，返回 `coragent-plugin-result-reference/1`：
Artifact ID、摘要、大小、有界预览和 `artifact_read` 参数。按 `next_offset` 继续读取。
存储 JSON 对非 ASCII 字符做转义，按字节分页后也能无损重建；大型错误详情和
嵌套 Core 调用回执同样适用。执行后存储失败不代表动作未执行，也不允许自动重放。
Durable 是受信任的进程内代码；返回值限制无法约束插件内部的内存分配。

解析器在突发调用间保持热态，空闲超过 `CORAGENT_PLUGIN_RESOLVER_IDLE_MS` 后自动退出并按需重建。不可变安装版本每次调用仍检查目录、文件的设备号、
inode、mode、大小、mtime、ctime，拒绝符号链接；元数据变化或 TTL 到期时重算摘要。
开发目录始终完整校验。因此消除的是重复 Python 冷启和文件内容哈希，目录遍历仍保留。

## 长任务并发与上下文控制策略

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CORAGENT_BRIDGE_WORKERS` | 8 | Python 内核桥接进程用于并行只读查询与并发 `job_start` 提交的线程池上限（1–32） |
| `CORAGENT_CONTEXT_INPUT_TOKENS` | 未设置 | 可选的显式输入 Token 软上限（`>= 8192`），供 Pi 后台压缩提前触发；跨上游 Prompt Cache TTL 的多阶段长任务建议设为 `65536–98304` |

只读工具（`read`、`grep`、`find`、`ls`、`task_read`、`research_read`、`research_search`、`job_status`、`job_logs`、`job_platforms`、`job_resources`、`artifact_read`）与 `job_start` 采用 `parallel` 执行模式，其余写状态与任务控制工具保持 `sequential`。`job_status` 支持可选短等参数 `wait_seconds`（0–30 秒）以减少快速本地作业的无效轮询；更长计算仍应通过 `task_update(wait)` 交由后台 `job-manager` 自动唤醒。
