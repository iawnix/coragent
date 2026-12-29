# 通过文档与命令接入外部任务

[English](EXTERNAL_JOBS.md)

外部执行目标允许 Skill 或安装环境提供队列所需的小型命令桥接程序。
CoRAgent 管理 Job 身份、持久回执、文件暂存、重启恢复与结果收集；桥接程序
负责原生提交语法和状态解释。它是可执行程序，无需作为 Python 插件导入
CoRAgent 进程。

[Qrun](QRUN.zh-CN.md) 通过 systemd 或 portable 运行方式提供 CPU／内存 FIFO 队列，本机与 SSH 远端
复用同一 handler 协议、文件暂存和回收。通过 `executor = "qrun"` 与独立的
`transport` 选择执行方式和连接方式。

## 配置执行目标

CoRAgent 与队列命令都部署在登录节点时：

```toml
[execution]
schema_version = 2
default_platform = "compute"

[execution.platforms.compute]
default_scheduler = "main"
schedulers.main.executor = "tri"
transport = "local"
schedulers.main.cluster_name = "compute"
storage.work_root = "/absolute/shared/coragent-jobs"
schedulers.main.handler = ["/usr/bin/python3", "/absolute/batch-schedulers-plugin/batch-schedulers/scripts/tri.py"]

[execution.platforms.compute.schedulers.main.handler_environment]
TRI_SOCKET = "/absolute/runtime/tri/server.sock"

[execution.platforms.compute.schedulers.main.submission.resources]
cpus = 4
memory_mb = 4096
```

将示例路径替换为本次安装的实际路径，并创建 `work_root`。
`/absolute/batch-schedulers-plugin` 使用 `install.sh plugin list --json` 返回的已安装插件 `path`。
使用 SSH 时必须选择提交主机上核验过的 handler 路径，该主机可以使用独立安装。
科学软件配置与
其它目标一样放在 `execution.platforms.compute.bindings` 中。`transport="local"`
表示提交命令在 CoRAgent 所在主机执行，计算节点由队列分配。多个本机命令
目标可以与 Qrun 目标共存，并分别指定集群名称。

从另一台主机提交时，将 `transport` 改为 `ssh`，设置 `ssh_host`，按需指定
`ssh_config`。此时 `handler` 与 `work_root` 是该主机上的路径。默认情况下，SSH 目标通过
rsync 暂存和收集文件；本机目标在控制端 Job 目录与 `work_root` 之间复制。
计算节点需要能以相同路径访问该目录，共享挂载由部署环境提供。
新的暂存执行目录同时按工作区身份和控制端 Job 路径划分；目录已存在时在提交前拒绝，
避免新请求与旧执行文件合并。恢复与收集仍使用各回执中记录的原执行目录。
运行入口在启动计算前核对每个声明输入文件的字节，包括声明输入目录内的文件。
本机和 SSH 裸机使用 Qrun，批处理队列使用对应的外部脚本。

`handler_environment` 配置提交命令的环境，与计算程序环境分开。
凭据优先沿用已有受保护的服务/连接配置。Job 保存目标配置摘要；修改连接地址
或桥接程序后，原 Job 不会被悄悄指向新目标。恢复原目标配置后继续核对任务。

## 在共享工作区直接执行

文件处理方式与命令连接、调度系统独立。`file_mode` 默认是 `"staged"`，保持上述
复制流程。如果控制端、提交端和计算节点共享工作区文件系统，可以配置：

```toml
[execution.platforms.compute]
default_scheduler = "main"
schedulers.main.executor = "tri"
transport = "local"
storage.file_mode = "shared"
storage.work_root = "/home/USER/DATA/coragent/workspaces"
schedulers.main.handler = ["/usr/bin/python3", "/absolute/batch-schedulers-plugin/batch-schedulers/scripts/tri.py"]
```

将目标合并到 `config.toml`，补齐实际连接环境和计算软件绑定。PBS、Torque、Slurm
及自定义处理器也使用相同选项。提交主机共享工作区时，同样可以用 `transport="ssh"`。
共享模式下 `work_root` 是允许执行的工作区父目录，不再创建另一份任务目录。
任务直接运行在工作区的 `runs/jobs/<job-id>/` 或请求指定的任务子目录中。

控制端会解析 `~/DATA` 等挂载别名；解析后的绝对任务路径必须在各节点一致可用，
不做路径映射。提交前通过临时文件双向读写检查提交端的共享存储。计算节点由调度器
分配后，执行入口先核对本任务的目录标记，才启动计算。
TRI 还将执行入口的哈希校验放入原生任务命令，计算节点必须通过校验才执行入口文件。
不同文件系统上的相同绝对路径并不代表共享存储。除了调度器成功状态，控制端
还必须读到计算节点写入的启动和退出证据；证据缺失时保持未知状态，不会宣称成功。
共享检查失败会报错，不会自动改成复制模式。

普通 Job 接口仍将声明的输入保存为任务目录中的快照，共享模式省去的是向执行端的
第二次传输。直接调用 `JobSpec` 时，输入和 stdin 需先放在任务目录内。收集在原地
检查声明输出是否存在、大小和哈希是否有效，并拒绝控制文件输出与符号链接越界；
不会把文件复制到自己，也不会删除研究工作区。已有的后端 `scratch_root` 和
`{scratch}` 设置可让计算临时文件留在节点本地，需要保留的结果写回任务目录。
这个选项不会额外自动清理临时目录。

任务回执记录文件处理方式和执行目录。状态查询、取消、恢复与收集均需保留原目标
配置和共享目录。安装验收会在共享根目录下创建专属临时工作区，成功后删除该临时
工作区；失败或执行结果尚不明确时保留现场，供诊断和恢复。

## 桥接协议

CoRAgent 按 argv 执行 `handler`，通过 stdin 发送一个 JSON 对象，接收 stdout
上的一个 JSON 对象及零退出码。诊断输出到 stderr。请求与响应均包含
`schema_version: "coragent-external-job/1"`，同一程序处理以下 `action`：

| 操作 | 输入 | 必需响应 |
| --- | --- | --- |
| `probe` | 协议版本和操作名 | 布尔值 `available`，可附 `error` |
| `submit` | 稳定的 `request_id`、`job_id`、执行目录 `cwd`、绝对路径 `script`、`resources`、可选 `queue` 与站点字段（`account`、`qos`、`constraint`、`gres`、`extra_args`）、有效 `timeout_seconds` | 非空字符串 `scheduler_id` |
| `status` | 原始提交字段及 `scheduler_id` | 对应的 `scheduler_id`、统一的 `state`、退出/结束证据 |
| `cancel` | 原始提交字段及 `scheduler_id` | 对应的 `scheduler_id`、布尔值 `accepted` |
| `recover` | 原始提交字段及稳定的 `request_id` | 已有的 `scheduler_id`，或确切查无记录后的 `found: false` |

运行脚本已经包含计算 argv、环境、stdin、超时和 stdout/stderr 重定向。
在给定 `cwd` 中提交该脚本即可。计算日志写入 `logs/`，退出证据写入执行目录。
外部 Job 会保留调度器分配的 GPU 可见性，Job 运行时使用桥接程序的观察确定终态。

状态包括 `submitted`、`queued`、`held`、`running`、`succeeded`、`failed`、
`cancelled`、`timed_out` 和 `unknown`。终态响应需要 `execution_finished: true`，
成功还需要整数 `exit_code: 0`。可选字段为 `started_at`、`finished_at`、`error`
及对象类型的 `diagnostics`。收到取消回执后继续观察状态；执行尚未停止时返回非终态。

```json
{"schema_version":"coragent-external-job/1","scheduler_id":"42","state":"succeeded","exit_code":0,"execution_finished":true,"diagnostics":{"node":"compute-a"}}
```

`recover` 使用提交前记录的稳定身份进行查找。提交响应丢失后，`job_reconcile`
调用它恢复已有任务，不重新提交。服务不可用、响应损坏或结果不明确时保持未知。
原生幂等标识/工作流标识使用传入的 `request_id`，以区分不同工作区、不同目标
中的相同 Job 编号。

## 编写 Skill 与扩展

资源选择、作业脚本约定和原生命令用法写在 Skill 中。需要持续观察时，通过
小型辅助程序转换成上述协议；辅助程序可以使用任何可执行语言。

随附的 [TRI 脚本](../packs/batch-schedulers/scripts/tri.py) 调用统一 `tri`
命令（`tri sub`、`tri ls`、`tri show` 和 `tri cancel`），通过 TRI 外部身份恢复任务。
[使用说明](../packs/batch-schedulers/skills/batch-schedulers/references/tri.zh-CN.md) 提供命令路径覆盖和节点选择方法。

[batch-schedulers](../packs/batch-schedulers/skills/batch-schedulers/SKILL.zh-CN.md) 统一维护 TRI handler
与 PBS/Torque/Slurm handler。[目标配置说明](../packs/batch-schedulers/skills/batch-schedulers/references/targets.zh-CN.md)
涵盖命令、历史记账要求和持久提交恢复。调度器差异在脚本和相应文档中维护。

验证新辅助程序时覆盖排队、运行、成功、失败、超时、取消，以及控制端重启和
提交响应丢失。检查从独立执行目录收集声明输出的过程。使用隔离队列或确定性
命令模拟，本仓库的测试状态统一放入 `local_debug/`。

## 逐作业资源

目标和后端配置中的资源是默认值，不是容量上限。执行器和脚本在准备时、`--` 分隔符之前
传入 `--cpus 12 --job-memory-mb 16384 --walltime 02:00:00`。可选的 `--gpus`、`--queue`、
`--queue-wait-seconds` 使用同一个合并入口，仍检查目标支持的字段和队列权限。
TRI 支持 CPU/内存/GPU，不接受 `queue` 或 PBS `select`。

每个字段按“目标默认值 → 后端默认值 → 明确的程序输入需求 → 本次 Job 申请”解析。
程序适配器在探测和提交之前检查矛盾，显式申请不会悄悄改写显式输入。
直接 Job 和验证器可传 `submission: {"resources": {"cpus": 12, "memory_mb": 16384}}`；
Python 的 `prepare`、`prepare_script` 使用相同的 `submission=` 参数。
直接 Job 不要同时在 `submission` 和 metadata 中指定资源。

Gaussian/PySCF 会留出至少 256 MiB 且不少于总内存 10% 的进程开销；这是默认预算，不能保证实际峰值。
显式 Gaussian 输入保持原样。路径和电子态 JSON 可以省略线程数及 Gaussian 内存，运行时读取已固定的
Job 资源。现有扫描、NEB 图像和交叉面计算是串行评估，图像数和曲面数不乘进 CPU 申请；不支持的并行参数
会被拒绝。xTB 和 CREST 的线程同样跟随申请。

最终资源进入工作身份、执行指纹和回执。修改资源必须重新准备；`job_start` 不允许覆盖请求文件或
prepared reference 的资源。软件环境、输入哈希和配置漂移校验继续保留。任意脚本会收到线程环境默认值，
但其内部并行度明确标为未验证；实际 CPU/内存限制由所选运行时或调度器负责。

TRI 负责节点容量、排队和分配。节点暂时忙碌以及默认 4 核均不代表硬件只能用 4 核。
12 线程共享内存任务需要某个合格节点单独满足容量，不能将多个节点的核数直接相加。

## 提交错误与任务身份

Handler 可以通过退出码零返回结构化错误：

```json
{"schema_version":"coragent-external-job/1","error":{"code":"invalid_request","message":"invalid resource request","retryable":false,"action_outcome":"not_submitted"}}
```

只有确定任务未被接收时，才使用 `action_outcome: "not_submitted"`。
CoRAgent 将其保存为没有调度器 ID 的失败 Job；`job_start` 立即返回
`state: "failed"`、`action_outcome: "not_submitted"` 和错误说明，完整错误保存在
`metadata.submission_error`。重复调用、Monitor 和结果收集均使用该记录，不再次提交。
修正后的工作使用新的请求身份，并在适用时遵循普通重复执行规则。
连接中断、身份冲突或接收结果不确定时使用 `action_outcome: "unknown"`。
`retryable` 只保留原生诊断含义，不授权自动重提；非结构化异常也仍需核对原任务。
Handler 操作任务前必须同时核对工作流身份和调度器 ID；队列重建后，数字 ID 单独不能证明身份。

在调用提交 handler 之前，校验、探测或文件准备失败也记录为 `not_submitted`，
并标记 `submission_error.phase: "preparation"`。恢复与收集使用本地失败证据，
不再访问不可用的队列或存储。已经调用提交接口后的连接异常仍保持不确定；
发现已有执行记录时，不会将其误判成一次新提交的准备失败。


### 可选批量观测

`probe` 返回值可声明 `"capabilities": ["status_many"]`。控制器随后发送
`{"schema_version":"coragent-external-job/1","action":"status_many","requests":[...原始 status 请求...]}`。
返回 `results` 数组，顺序与请求一致，每项为正常状态或结构化错误；每项仍校验调度器身份、
请求指纹、终态证据及共享存储。Qrun 支持每批 1–256 项，并复用一次队列视图。

适配器还可以在成功的状态响应里返回 `diagnostics.status_many: true`，允许后续轮询
跨工作区合并。Host 按持久化执行路由在内存中记录这项能力，已确认的路由在同一工作区
批量查询时也会跳过额外探测。远端实时查询成功且未声明这项能力时，Host 清除记录。
本地缓存、人工结案和传输错误均不改变记录。发送批量请求前，监控进程
再次校验执行路由、工作区、监控记录和回执。每条结果在原工作区独立提交，两个工作区
使用相同的 Job 编号或监控编号也能分别处理。

未声明跨工作区能力时，批量查询仍限定在单个工作区。没有批量能力的适配器继续逐条查询。
批量失败后不会立即逐条重试。请求过大时在发送前拆批，明确的只读 `response_too_large`
错误也会触发拆批。Host 默认每批最多 64 个 Job。已到期的轮询和重试优先，批次仍有空位
时才允许正常轮询提前并入，最多提前一个周期的 5%，上限为 250 毫秒。
失败重试仍遵守原有的退避时间。
配置见[运行时策略](RUNTIME_POLICIES.zh-CN.md)。


### 可选恢复围栏（`recover_fence`）

`probe` 返回值也可在 `capabilities` 中声明 `"recover_fence"`。当 `recover` 返回
`{"found": false}` 时，控制器会携带原请求身份再次发送带 `"fence_if_missing": true`
的 `recover`。声明该能力的适配器必须将其与 `submit` 串行化：若作业已受理则返回原回执；
若确实缺失，则针对该 `request_id` 持久化写入未启动的 `cancelled` 回执，使迟到的
`submit` 无法启动重复计算。未声明 `recover_fence` 的适配器不会收到 `fence_if_missing`，
缺失回执继续保持 `unknown`。
