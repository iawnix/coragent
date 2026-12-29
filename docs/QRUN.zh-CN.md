# Qrun：本机与 SSH 作业队列

[English](QRUN.md)

Qrun（Queue + Run）是支持可配置调度策略（`fifo`、`fifo-skip-unfit` 或 `backfill`）的单机 CPU／内存／GPU 队列。
CoRAgent 管科学 Job、输入传输和结果回收；Qrun 管排队、资源预留和执行记录。
本机和 SSH 远端使用同一程序，需要 Python 3.11+。现代 Linux 使用用户级 systemd
和 cgroup v2；CentOS 7 等旧系统可使用无需 root 的 portable 运行方式。

## 执行目标配置

`transport = "local" / "ssh"` 与 `executor` 独立选择。executor 支持
`qrun`、`pbs`、`torque`、`slurm`、`tri`、`external`。本机和远端裸机统一使用 Qrun，
其他执行器需要对应 handler，支持多个本机目标。
旧的 `driver`、`supervisor`、`scheduler`、`type` 配置字段及直接 process/systemd
执行器已经移除。旧配置需改写为 `transport + executor`，旧直接执行回执不会交由
Qrun 接管。systemd 作为 Qrun 内部的进程管理机制。

完整配置见 [job.qrun.example.toml](../config/job.qrun.example.toml)。handler、软件绑定、
工作目录均指执行主机上的路径。将 handler 设置为资源创建返回的稳定绝对路径数组；
独立管理时也可以使用非交互 PATH 中的 qrun 命令。
SSH 上传／回收模式需要两端都有 rsync；共享模式沿用现有文件系统验证。
每个 Job 必须明确请求 CPU 和内存，可以由目标／软件默认配置提供。

## 由插件管理资源池

先安装独立 Qrun 插件，再显式创建资源。Core 安装与升级不创建或修改队列。

```sh
./install.sh plugin install /absolute/qrun.tar.gz --install-root /absolute/coragent
./install.sh resource plan pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource apply pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource inspect pool --install-root /absolute/coragent
```

`pool.json` 示例（替换执行主机上的路径，明确容量预算）：

```json
{
  "transport": "local",
  "state_dir": "/home/USER/.local/state/qrun",
  "work_roots": ["/home/USER/jobs"],
  "cpus": 8,
  "memory_mb": 16384,
  "runtime": "portable",
  "start": true
}
```

远端设置 `transport: "ssh"`、`ssh_host`，可选 `ssh_config` 和 `python`（默认 python3）。
路径属于执行主机，仅发送独立 Qrun 程序、Provider 与明确的资源请求。
同一用户使用一个规范主机别名和资源池，不创建重复的容量预算。
执行主机的 Python 3.11+ 必须独立可用。`start: false` 只准备文件，不启动服务；
systemd 方式事先启用 lingering。执行入口的 handler 设置为 apply 返回的精确 argv。

宿主在外部操作前固定 Provider 身份和摘要。创建失联保留 unknown，先运行
`resource reconcile pool`，禁止通过 `apply` 静默改绑已有实例 spec。
显式变更配置或升级 Provider 可使用 `install.sh resource update pool --spec /absolute/pool.json`
（会先通过 `plan` 校验再切换固定版本），在线调整容量也可使用 `qrun config`。
插件升级不会自动替换已有实例固定的 Provider 版本。

```sh
./install.sh resource destroy pool --install-root /absolute/coragent
./uninstall.sh --cancel-resource-jobs
./uninstall.sh --purge-resource-state
```

未结束 Job 阻止退役，除非明确取消。purge 只删除所属队列历史，不删除计算工作目录。
退役失败保留所有权与私有卸载入口。停用或移除插件不会删除资源；其清理仍使用固定版本。
独立安装的 Qrun 不属于 Core 的资源归属。协议见[扩展契约](EXTENSIONS.zh-CN.md)。

## CentOS 7 / portable 运行方式

portable 是 Qrun 内部的运行方式，执行器仍为 `qrun`，与 `transport = local/ssh`
独立。它使用 Linux 子进程收养机制（subreaper）、进程身份记录和取消标记管理作业，
不要求 systemd 用户服务或可写 cgroup。后台队列脱离 SSH 会话；当主机存在 `crontab`
时，安装器为当前用户添加带归属标记的 crontab 条目（开机启动与每分钟保活检查），卸载
只移除该资源池的条目。在未安装 `crontab` 的极简容器（如 Docker / Colab）中，portable
会直接运行后台守护进程而不启用 cron 看门狗（`UnitFileState=disabled`）。`--runtime auto`
会实际探测用户 systemd 与所需 cgroup v2 控制器，不可用时自动回退到 `portable`。

两种运行方式都提供持久化 FIFO、CPU／内存预算、超时、取消、结果记录和队列恢复。
portable 对并发作业分配不重叠的 CPU 核心集合，子进程继承 CPU affinity；
内存以整个进程树的 RSS 定期采样，超过预算后终止。**RSS 采样不是内核内存硬限制**：
用量可能在采样之间超限，共享页也可能重复计数，不适合作为不可信作业的隔离边界。

正常完成、取消和超时都会收养、终止并回收脱离进程组或双重 fork 的后代，再写入完成
记录。队列重启不重跑已有作业；若作业监督进程被外部 `SIGKILL` 强制杀死，无法确认
后代已退出时会保持 `unknown` 并保留预算，需要人工处理，不宣称与 cgroup 隔离等价。

独立部署示例：

```sh
python3 -B /home/agent/soft/Qrun/qrun.py \
  --state-dir /home/agent/soft/Qrun/state \
  install --runtime portable --cpus 112 --memory-mb 377221 \
  --work-root /home/agent/soft/Qrun/jobs
```

资源 spec 使用 `"runtime": "portable"` 选择 portable。查看状态使用安装返回的 program 和 `--state-dir`，执行
`service status`。`service stop` 只是临时停止守护进程，已启用的 cron 会在下一分钟重新启动；
暂停派发应使用 `pause`，恢复使用 `resume`；
持久停用请走卸载流程。`probe` 响应会报告实际 runtime 和 memory_enforcement。

## systemd 独立安装（可选）

从独立 Qrun 插件复制 `scripts/qrun.py` 到执行主机。该文件只使用标准库，无需完整 Agent 或模型配置。分别在执行主机运行：

```sh
loginctl enable-linger USER
python3 -B /absolute/path/qrun.py \
  --state-dir /home/USER/.local/state/coragent/qrun \
  install --runtime systemd --cpus 32 --memory-mb 65536 \
  --work-root /home/USER/DATA/qrun-jobs
```

替换 USER、路径和预算。安装检查用户管理器及 lingering（保证退出登录后继续运行），
创建私有资源池，将程序复制到内容版本固定的路径，安装、启用并启动用户服务。
返回的 JSON 包含 unit、unit_path、program，以及填入 CoRAgent 的完整 handler 数组。
`--no-start` 只写文件；`init` 只创建资源池，`serve` 前台运行队列，`unit` 输出服务定义。

每个用户、每台执行主机使用一个规范资源池。多个工作区、SSH 别名应连接同一池。
独立资源池不能重复声明同一份预算。Qrun 不会替其他用户或软件预留整台机器。
状态应保存在持久化本地文件系统，并与允许的工作根目录分离。

## 排队与恢复

- CPU、内存及（配置 GPU 时）GPU 预算同时足够才启动；超过总容量的请求直接失败。
  调度策略支持 `fifo`（默认严格 FIFO）、`fifo-skip-unfit`（跳过超过缩容预算的作业）
  和 `backfill`（小作业回填空闲槽位）。
- 在 `backfill` 策略下，可通过 `--reserve-after-seconds N` 启用大作业防饿死预留：
  队首受阻作业等待达到 `N` 秒后锁定其所需 CPU／内存／GPU 预算，后续小作业仅能回填预留之外的空闲容量。
- 启用 GPU 池（`--gpus N`，可选 `--gpu-ids 0,1`）时，`probe`/`status`/`resources`
  会附带本机 GPU 硬件探测结果 `gpu_probe`，并在作业启动时同时注入 `CUDA_VISIBLE_DEVICES`
  与 `ROCR_VISIBLE_DEVICES`（GPU 池中的纯 CPU 作业设为 `""` 隔离显卡可见性）。
- 可选 `--pin-cpus`（用于 `init`/`install`/`config`）为每个活动作业分配不重叠的独占逻辑核
  （systemd 下通过 `AllowedCPUs` 实施，portable 下通过 `sched_setaffinity` 实施）。
- 队列不依赖 SSH 或 CoRAgent 持续在线。停止队列服务不停止独立计算服务，重启先恢复。
- 启动前通过 SQLite 提交身份与预留；重复请求返回原编号。响应丢失不自动重跑。
- 取消意图持久化并阻止迟到的启动。已受理不等于已终止；取消前已保存的完成结果保留。
- 计算及 cgroup 后代均终止后才释放资源。证据缺失时保持 unknown 并保留资源。
  主脚本退出后仍有后代存活，也会停止整个 cgroup。
- 结果不依赖服务一直存在。主机重启后保留已有结果，否则将活动作业标记失败，不自动重跑。
- queue_wait_seconds 仍用于 CoRAgent 等待观察，不自动使作业过期。
  第一版保留历史，不做多节点分配。

## 资源、作业、日志与控制

以下命令使用已安装的 `qrun` 包装器；没有包装器时，使用安装返回的 program 并加上
`--state-dir /实际状态目录`。本机与 SSH 远端命令完全相同：

```sh
qrun sub --cpus 4 --mem 8G --chdir /home/USER/jobs -- ./run.sh
qrun sub --cpus 2 --mem 4G --chdir /home/USER/jobs --wait -- python3 calc.py
qrun wait 4 --timeout 3600
qrun status                           # 队列总览、服务在线情况
qrun resources                        # 总预算、预留、可派发、主机实际可用内存
qrun jobs                             # 未完成作业，按 FIFO 顺序
qrun list                             # 兼容旧调用的完整账本 JSON 导出
qrun list --json                      # 显式 JSON 导出，与 list 相同
qrun jobs --all --limit 20             # 包括历史，最新优先
qrun jobs --state failed               # 可重复 --state 筛选
qrun show 4                           # 数字作业编号
qrun logs 4                           # 最近 16 KiB 标准输出
qrun logs 4 --stream stderr --follow   # 跟随错误输出，作业结束后退出
qrun watch                            # 每两秒刷新资源和作业
qrun pause                            # 持久暂停派发，已有作业继续运行
qrun resume
qrun config --cpus 112 --memory-mb 377221 --policy backfill --reserve-after-seconds 600 --pin-cpus
qrun cancel 4
```

`qrun sub` 允许人工通过 `--script` 或 `-- COMMAND [ARGS...]` 直接提交作业（底层复用与 CoRAgent 相同的幂等提交协议），支持人类友好内存写法 `--mem 4G` 及 `--wait` 阻塞等待；`qrun wait <id>` 阻塞等待作业进入终态（成功退出 `0`，`--timeout` 超时退出 `124`，失败返回作业非零退出码）。

在 com30 上：

```sh
ssh agent.com30 /home/agent/soft/Qrun/qrun resources
ssh agent.com30 /home/agent/soft/Qrun/qrun jobs --all
ssh agent.com30 /home/agent/soft/Qrun/qrun show 4
```

作业编号为池内持久递增的数字，例如 `4`；提交／恢复回执中的 `scheduler_id` 为同一编号的字符串。跨主机使用时同时保留目标／资源池身份。
这些命令支持 `--json`，查询响应标记 `qrun-view/1`；`jobs` 支持 `--limit`（1–100）
与 `--offset` 分页。`watch --count N` 可限定刷新次数，Ctrl-C 结束显示。
`list` 保留旧的完整账本 JSON 数组、字段和升序，终端和管道行为一致，不破坏旧脚本；
`list --json` 是显式的等价写法。该导出不包含在线／新鲜度标记。
人工查看历史使用 `jobs --all --limit 20`，自动化查询使用同一命令加 `--json`。

交互终端使用颜色强调：成功为绿色，运行／启动为青色，排队／暂停／取消和等待原因为黄色，
失败／超时／未知、离线提示及超出预算为红色。状态文字始终保留，颜色只是辅助。
重定向或管道输出、设置 `NO_COLOR`（包括空值）、`TERM=dumb` 时不着色；JSON 输出不含颜色。
例如 `NO_COLOR=1 qrun jobs`。`qrun --help` 按查询、控制、安装维护分组；内部协议与执行入口
仍可由安装器和守护进程调用，但不列入日常帮助。`qrun --help-all` 提供自动化与完整入口说明。

资源显示区分三种含义：

- **调度预算**：配置的 CPU／内存总额；预留涵盖 starting、running、stopping、unknown。
  可派发资源等于预算减预留，不会因为作业暂时没用满就把这部分重复派发。
- **作业实际用量**：采样 CPU 核当量、内存、累计 CPU 秒、采样内存峰值和采样时间。
  portable 使用进程树 RSS，systemd 使用 cgroup v2。缺失或超过三秒的活动作业采样标记
  stale，不冒充零用量。历史保留最后采样；旧版本作业可能没有用量与日志。
- **主机资源**：逻辑 CPU、进程允许使用的 CPU 数、主机 CPU 忙碌比例、MemAvailable
  和负载。它包含 Qrun 外的程序；主机空闲不等于 Qrun 可派发，Qrun 预算也不保证外部
  程序不会争用内存。portable 的 RSS 采样峰值不是精确峰值，也不是内核硬限制。

`show` 给出请求资源、工作目录、运行／等待时长、退出码、错误、取消／清理状态及排队原因：
paused、资源不足、前序 FIFO 作业阻塞、超过缩容后预算、等待下次派发。
严格 `fifo` 下，超过新容量的队首会阻塞后续作业；可提高预算、明确取消该作业，或切换为 `fifo-skip-unfit`／`backfill` 调度策略。

在线缩容不会终止已有作业；超出新预算的部分显示为 overcommitted，等待资源释放后再派发。
portable CPU 预算上限为当前允许使用的逻辑 CPU 数，内存预算不能超过主机物理内存。
`pause` 在服务重启后保留；查询、取消、回收和正在运行的作业均继续。
**只有代码升级仍要求排空队列，日常增减资源预算不要求排空。**

守护进程不可达时，查询读取历史账本并明确标记 OFFLINE/stale；不把历史状态当作实时运行证据，
也不允许离线修改队列。日志默认读 CoRAgent 作业的 logs/stdout.log 或 stderr.log，
直接脚本读 Qrun 捕获的输出；只允许固定日志文件，拒绝符号链接，单次最多读取 64 KiB。
日志保留在磁盘，不自动轮转或清理；长期输出较多的作业需自行规划磁盘容量。
CoRAgent 的 `job_probe` 现在返回同一队列总览，普通 Job 状态 diagnostics 包含用量与排队原因。
缺失的单作业采样使用 `available=false` 和空测量值。汇总的 `job_usage.cpu_cores`、`memory_mb`
兼容保留原含义：只对新鲜采样求和，可能只是部分作业。新增 `complete`、`total_cpu_cores`、
`total_memory_mb`：存在缺失／过期活动采样或服务离线时，总量为 null；在线且无活动作业时为完整的零。

## AI 与程序接口契约

人使用表格，AI／程序显式使用 `--json`。输出格式不随终端／管道改变，只有颜色自适应；
操作命令不询问交互确认。`--help`、`--help-all` 始终输出文本，即使同时提供 `--json`。

### JSON 格式和退出码

`status`、`resources`、`jobs`、`show`、`logs`、`watch`、`sub`、`wait`、`pause`、`resume`、`config`、
`cancel`、`resolve` 支持 `--json`。成功结果保留所有原有顶层字段，新增 `cli_version: "qrun-cli/1"`、
`ok: true`、`command`（调用的命令名）。失败同样包含版本、`ok: false`、`command` 和
`error`，其中有 `code`、`message`、`retryable`、`action_outcome`、`recovery`。
参数解析失败时 `command` 为 null。消费者必须容忍新增字段。CLI 版本、查询版本
`view_version: "qrun-view/1"`、handler 的 `schema_version` 各自描述不同边界。

退出码：0 表示成功响应（包括明确标记为过期的离线读取），1 表示操作失败，2 表示参数解析
失败，130 表示 JSON 命令被中断。还要检查 JSON 字段，不能只看退出码。
stdout 只放 JSON 结果；帮助文本和兼容的 `list` 数组是 CLI 对象格式的例外。
`watch --json`、`logs --follow --json` 输出逐条立即刷新的 **JSON Lines**；后续发生错误时
追加一条错误记录，以非零码退出。有限观察用 `watch --count 1 --json`，其中 overview 和 jobs
是分别读取的快照，不保证同一时刻。

```sh
qrun jobs --all --limit 20 --offset 0 --json
qrun show 4 --json
qrun logs 4 --stream stderr --bytes 4096 --json
qrun watch --count 1 --json
qrun cancel 4 --json
```

例如 `qrun jobs --limit invalid --json` 返回退出码 2 和以下结构：

```json
{"cli_version":"qrun-cli/1","ok":false,"command":null,"error":{"code":"invalid_arguments","message":"argument --limit: invalid int value: 'invalid'","retryable":false,"action_outcome":"not_submitted","recovery":"Check qrun COMMAND --help and correct the arguments."}}
```

| 错误码 | 含义与处理 |
| --- | --- |
| `invalid_arguments` | 按子命令帮助修正参数。 |
| `job_not_found` | 核对执行主机、资源池和数字编号。 |
| `state_unavailable` | 无法读取本地配置／账本，检查安装、目录与权限。 |
| `qrun_unavailable` | 守护进程不可达或回执丢失，修改操作可能已生效。 |
| `response_too_large` | 缩小作业页或日志片段。 |
| `qrun_error` | 其它守护进程／运行时拒绝或错误，查看说明及当前状态。 |
| `interrupted` | 客户端被中断，进行中的修改可能已经生效。 |

`retryable` 是诊断信息，**不表示可以直接重复修改操作**。保留守护进程的 `action_outcome`；
`unknown` 不等于明确拒绝。CLI 参数解析错误的 `not_submitted` 表示尚未派发请求。
控制操作丢失回执后，先查询 `config`、`status` 或 `show` 核对是否已生效；程序不会自动重试。
提交任务则遵循下述身份／恢复流程。

### 观测、单位与分页

- 作业 ID 是池内递增数字的字符串，同时保存主机和资源池身份。CoRAgent 工作区 Job ID
  属于另一命名空间。
- `online` 只证明联系到了守护进程，不证明每个进程都刚刚被独立核实。`source` 为 `daemon`
  或 `ledger`，`state_basis` 始终是 `ledger`。`observed_at` 是生成视图的时间，并非逐个
  检查进程的时间。离线标记 `stale=true` 并保留 `last_heartbeat`（可能为 null）；历史
  `running` 不能作为进程存活证据。
- CPU 预算是逻辑 CPU 数，`cpu_cores` 是采样核当量；所有 `_mb` 内存字段单位是 **MiB**，
  时长单位是秒，时间戳是 UTC ISO 8601。缺失值为 null 或明确标记 unavailable，不能解释成零。
- 检查 `job_usage.complete` 与总量字段判断当前采样是否完整；逐作业使用 `usage.available`、
  `stale`、`sampled_at`、`final`。未检查覆盖范围时，不能把兼容的“新鲜采样之和”当作完整总量。
- `jobs` 默认只列未完成作业，FIFO 顺序；`--all` 含历史、最新优先；仅终态的 `--state` 筛选
  也按最新优先。返回 `order`、`total`、`limit`、`offset`、`has_more`、`next_offset`；
  按 next_offset 继续，直到 null。各页是实时快照，期间提交或状态改变可能使行移动；
  按 ID 去重，必要时重新扫描，不能当作冻结的全量导出。
- `logs` 返回有界的 `text`、字节 `offset`、`identity`、`eof`、`reset`、`finished`。
  用返回的 `--offset`、`--identity` 继续读取，追加内容不会重复返回；文件变化或截断时
  从零重新读并设置 `reset=true`。UTF-8 不完整／非法字节会替换解码，这是文本视图而非二进制导出。
- 取消成功仅表示 `accepted=true`。继续查询 `show ID --json`，确认 `job.execution_finished`、
  `state`、`cancel_requested`、`cleaned`。完成结果可以先于取消生效，`unknown` 仍保留资源；
  调度成功不代表科学结果有效。

### handler 协议与恢复

`qrun --state-dir /绝对路径/资源池 handler` 从 stdin 读取一个 JSON 对象，返回一个
`coragent-external-job/1` 响应。原有响应结构及协议错误返回退出码 0 的行为保留，
不加入 CLI 元数据；必须读取 `error`，不能只看退出码。提交／状态契约另见
[外部作业协议](EXTERNAL_JOBS.zh-CN.md)。

提交请求示例（路径必须已经存在于执行主机允许的工作根目录内）：

```json
{"schema_version":"coragent-external-job/1","action":"submit","request_id":"example-001","job_id":"example-job","cwd":"/srv/qrun/jobs/example","script":"/srv/qrun/jobs/example/run.sh","resources":{"cpus":1,"memory_mb":512},"timeout_seconds":60}
```

发送前保存完整请求。成功回执提供 `scheduler_id`；回执丢失时保留所有身份字段
（`request_id`、`job_id`、`cwd`、`script`、`resources`、`queue`、`timeout_seconds`），
仅把 `action` 改成 `recover`。找到记录时返回原编号，不要生成新 request_id 重试。
查询和取消使用相同身份字段，加返回的 scheduler_id，action 分别为 `status`、`cancel`。
同 ID 不同内容会被拒绝。`found=false` 只是当时未找到记录，不授权创建新身份；
重复发送同一合法提交身份仍由守护进程去重。

若 `probe.capabilities` 包含 `recover_fence`，恢复请求还可带上
`fence_if_missing: true`。守护进程将此操作与提交串行处理：已有作业保留原编号和状态；
确实缺失的请求写入未启动的 `cancelled` 回执，之后迟到的同身份提交只返回该取消记录，
不会启动计算。普通历史清理会保留这些身份记录。CoRAgent 使用此能力解除缺失回执，
不重放原提交；不支持此能力的旧适配器在查不到回执时仍保持 `unknown`。

安装时会从命令行使用的同一份套接字客户端生成独立的 `handler.py`。本机和 SSH 请求
只启动一次 Python，无需加载调度器、数据库和命令行解析器。原有入口路径和 JSON 协议保持
不变。Qrun 在状态诊断中声明支持[跨工作区批量观测](EXTERNAL_JOBS.zh-CN.md#可选批量观测)。

守护进程最多并行处理 16 个请求，Unix socket 监听队列长度设为 128，每个请求的读取时限
为 5 秒。只读查询使用独立的 SQLite WAL 快照，同一次 `status_many` 中的作业共享一份
账本快照。资源用量文件单独采样。调度线程每批最多查询 128 个 systemd 单元，无法确认
作业状态时保留其资源。

启动后，后台线程每 10 秒检查一次运行时和已配置的 GPU，配置变化后也会刷新。
`probe` 读取健康样本和队列总览，无需执行 systemctl 或触发调度。如果采样失败、
样本与配置不符、样本已满 30 秒，或调度线程连续 30 秒未完成一轮调度，探测会报错。
采集延迟期间仍可查询账本中的作业状态。

提交、恢复时写入的防重复执行记录和取消请求由同一个写入端串行处理。
即使调度线程还在采集其他作业的状态，守护进程也能在请求落盘后返回回执。
实际启动和终止可能要等本轮采集结束。取消后请检查 `execution_finished` 确认作业已退出。

Unix socket 连接队列拥堵时，客户端只在连接尚未建立前、请求超时范围内有限重试。
提交发送前的连接失败明确返回 `not_submitted`；发送或读取回复失败仍为 `unknown`，
不会自动重放请求。

人工命令和 handler 共用队列实现：

| CLI 命令 | handler action 与字段 |
| --- | --- |
| `status` | `overview`（handler 的 `status` 需要完整作业身份） |
| `resources` | `resources` |
| `jobs` | `jobs`：`all`、`states` 数组、`limit`、`offset` |
| `show ID` | `show`：`identifier` |
| `logs ID` | `logs`：`identifier`、`stream`、`bytes`，可选 `offset`、`identity` |
| `pause`、`resume` | `pause`、`resume` |
| `config` | 读取用 `overview`；修改用 `configure`（支持 `cpus`、`memory_mb`、`gpus`、`gpu_ids`、`scheduling_policy`、`reserve_after_seconds`、`pin_cpus`） |
| `cancel ID` | `cancel_job`：`identifier`（handler 的 `cancel` 使用完整作业身份） |
| `resolve ID` | `resolve_job`：`identifier`、`state`、`reason` |

所有 handler 请求都带 schema_version，且要求守护进程在线；只读离线回退属于人工命令层。
`maintenance`、`serve`、`_run`、`_portable-run` 和 `service ensure` 是安装器／守护进程入口，
不是另一套提交 API；完整帮助可以发现它们，机器提交仍应使用 handler。

## 运维

使用安装返回的 program、同一 `--state-dir`，执行 `jobs`、`list` 或 `cancel 4`。完整账本导出用 `list --json`。
CoRAgent 普通 Job 的状态、取消、恢复、回收接口保持可用。队列记录包含本机路径，应保密。

独立安装的队列升级时先排空／取消作业、停止队列服务，再用原配置执行 install；活动服务通过锁拒绝
重新安装。init/install 不覆盖已有池配置。日常调整预算使用在线 `config` 命令，
无需排空或停止，不要直接编辑运行中服务的 config.json。不要通过删除账本解决结果不明的作业。
移除时先排空／取消，停止并禁用记录中的 unit，删除 unit_path，再执行
`systemctl --user daemon-reload`；按需要保留历史。卸载 CoRAgent 不会移除独立安装的队列
或停止其计算。

确定性测试覆盖 FIFO、资源竞争、取消、响应丢失、重启、超时、真实脚本和模拟 SSH。
system-services 通道使用已登记、隔离并审计清理的真实服务，验证资源限制、恢复及
脱离进程组的后代取消。测试不代表已连接或部署到某台实际远端服务器。
