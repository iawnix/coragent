# TRI 基础设施运维

## 范围

本部署文档使用已安装的 TRI 与系统服务命令。Job 提交、资源转换、取消与恢复使用 [batch-schedulers](../packs/batch-schedulers/batch-schedulers/SKILL.zh-CN.md)。

[English version](TRI_OPERATIONS.md)

## 确认安装

定位 `tri-server`、`tri-client` 和 `tri`，通过 `tri --version` 与安装元数据记录版本/构建身份。用 `tri-client --help` 和 `tri --help` 核实当前参数。服务端入口会启动服务，应通过服务定义识别它。

确认服务所属用户、system/user 服务类型、Unix socket/TCP 地址、TLS/令牌配置、数据库路径和已注册节点。认证令牌与 TLS 私钥保留在受保护文件（`0600`）中。在协议 v4 中，CLI 命令始终通过本地 `tri-server` Unix socket 连接（`TRI_SOCKET`，默认依次检查 `$XDG_RUNTIME_DIR/tri/server.sock`、`/run/user/<uid>/tri/server.sock`、`/run/tri/server.sock`），通过内核凭据（`SO_PEERCRED`）认证；TCP 端口仅用于计算节点 RPC。

## 部署与维护

[服务部署](#服务部署与维护)说明服务端/客户端安装、服务单元、共享路径、资源声明、验收、备份、升级和历史保留。单机同时运行服务端与客户端；多计算节点以不同节点名注册到同一队列服务端。

用 `tri node --json`、`tri node --check` 与 `tri-client --check` 检查注册、容量、隔离状态（`hold`）、cgroup 和资源强制执行，并检查实际服务端/客户端单元及日志。连接失败时检查地址、socket 权限、TLS/节点令牌配置、服务健康和网络；协议不匹配时核对服务端、CLI、客户端构建身份（协议 v4）；节点离线或被隔离时先检查客户端服务、心跳连接及未解决的 `unknown` 任务，再调整声明容量或通过 `tri admin confirm-stopped` 确认停止。

## 验证维护结果

修改服务或容量后，核对节点注册、已有 attempt，并执行部署说明中的有限诊断任务。登录主机检查不能证明计算节点软件就绪，逐节点检查使用[软件验收流程](../packs/batch-schedulers/batch-schedulers/references/tri.zh-CN.md)。

交付时说明受影响服务/节点和验证结果。单个排队、失败、失联或取消 Job 的分析见[TRI 任务诊断](../packs/batch-schedulers/batch-schedulers/references/tri-diagnosis.zh-CN.md)，维护时保留已有执行身份。

## 服务部署与维护

### 安装与拓扑

使用选定的 TRI 发行版本，或在源码中执行 `cargo build --locked --release --bins`。将 `CARGO_HOME` 和 `CARGO_TARGET_DIR` 设置到安装/构建区域，测试构建使用仓库私有测试目录。从同一次构建安装 `tri-server`、`tri-client` 和 `tri`，保留旧程序及服务配置以便回退。

一个服务端管理队列数据库，每台参与计算的主机运行一个具有唯一节点名的客户端；单机同时运行两者。在服务端主机上通过本地 Unix socket 执行 CLI（`tri`），远程主机通过 SSH 登录服务端执行。多机任务需要一致的输入、输出和程序路径，通常使用共享文件系统。SQLite 数据库放在服务端本地磁盘。

### 显式配置环境

启动服务端前设置绝对路径。`TRI_DATA_DIR` 默认是 `./data`，`TRI_DB` 默认是 `TRI_DATA_DIR/tri.db`；显式设置可使服务重启与启动目录无关。

| 进程 | 配置项 |
| --- | --- |
| 服务端 | `TRI_SOCKET`、`TRI_SOCKET_MODE`、`TRI_SERVER_ADDR`、`TRI_DATA_DIR`、`TRI_DB`、`TRI_NODE_TOKEN`（或 `TRI_NODE_TOKENS_FILE`；旧变量 `TRI_AUTH_TOKEN`）、`TRI_TLS_CERT`、`TRI_TLS_KEY`、`TRI_ADMINS`、`TRI_USER_MAX_CPUS`、`TRI_USER_MAX_GPUS`、`TRI_RESERVE_AFTER_SECONDS` |
| 计算客户端 | `TRI_SERVER_ADDR`、`TRI_NODE_TOKEN`（旧变量 `TRI_AUTH_TOKEN`）、`TRI_TLS_SERVER_FINGERPRINT` 或 `TRI_TLS_CA`、`TRI_NODE`、`TRI_TASK_USER`（或 `TRI_ALLOW_USERS`/`TRI_ALLOW_GROUP`/`TRI_CHECK_USER`）、`TRI_NODE_ADDRESS`、`TRI_NODE_CPUS`、`TRI_NODE_MEMORY`、`TRI_NODE_GPUS`、`TRI_NODE_GPU_DEVICES`、`TRI_NODE_SCRATCH` |
| CLI | `TRI_SOCKET`（仅支持本地服务端 Unix socket；通过 `SO_PEERCRED` 与 `tri user` 多用户 RBAC 认证） |

服务端和客户端分别使用服务所属用户可读的环境文件，权限设为 `0600`。Systemd `EnvironmentFile` 中填写实际绝对路径，不使用 shell 变量展开。多节点集群优先配置按节点令牌（`TRI_NODE_TOKENS_FILE`）或共享 `TRI_NODE_TOKEN`，并启用 TLS（服务端配置 `TRI_TLS_CERT`/`TRI_TLS_KEY`，客户端配置 `TRI_TLS_SERVER_FINGERPRINT` 或 `TRI_TLS_CA`）；非回环 `tri-server` 未配置节点认证将拒绝启动，root 运行的 `tri-client` 未配置 TLS 将拒绝明文非回环连接（除非显式设置 `TRI_ALLOW_INSECURE_TRANSPORT=1`）。单机绑定回环地址。

按实际可供队列使用的容量设置 CPU、内存和 GPU，为其它应用预留资源。`TRI_NODE_SCRATCH` 指向可写的节点本地目录。GPU 客户端会发现设备路径，非标准设备用 `TRI_NODE_GPU_DEVICES` 指定。任务获得 CPU 集合、GPU 可见性/设备规则，以及申请内存时对应的 cgroup 内存限制。

### 服务定义

先通过 `systemctl --user list-unit-files 'tri*'` 和 `systemctl list-unit-files 'tri*'` 识别现有服务，按实际 system/user 类型检查和修改。任务可由系统管理的执行账户运行，也可使用获得委派的用户管理器；以安装版本与配置为准，不能仅凭客户端服务类型推断任务类型。

新建用户服务时，可将以下服务端模板放入目标用户的 systemd 单元目录。把 `/ABS/TRI_BIN` 替换为安装的程序目录，并先创建引用的环境文件：

```ini
[Unit]
Description=TRI queue server
[Service]
Type=simple
EnvironmentFile=%h/.config/tri/server.env
ExecStart=/ABS/TRI_BIN/tri-server
Restart=on-failure
RestartSec=2
UMask=0077
[Install]
WantedBy=default.target
```

创建对应的 `tri-client.service`，将相关两行分别改为 `client.env` 和 `tri-client`（多用户或 GPU 隔离建议采用 root 运行的系统服务 `tri-client.service`，配置 `TRI_TASK_USER` 或 `TRI_ALLOW_USERS`/`TRI_ALLOW_GROUP`）。每台主机使用各自的客户端配置。执行 `systemctl --user daemon-reload` 后先启动服务端，再启动客户端。需要用户服务长期运行时，在主机配置阶段为服务账户设置 login linger。通过 `tri-client --check` 和 `tri node --check` 检查计算主机的 cgroup v2、systemd 管理器及资源强制执行能力。

用户服务日志用 `journalctl --user -u "$TRI_UNIT" -n 100 --no-pager` 读取，系统服务使用对应的系统日志。服务名使用实际发现的单元名。

### 验收与资源调整

`tri node --check` 通过后，选择共享的绝对路径诊断目录 `TRI_CHECK_DIR`，以及本次安装内唯一的新 `TRI_CHECK_ID`。创建目录后提交：

```bash
tri sub --json --name ops-check --request-id "$TRI_CHECK_ID" \
  --chdir "$TRI_CHECK_DIR" --cpu 1 --mem 64M --timeout 30 \
  --output 'tri-%j.out' --error 'tri-%j.err' -- /bin/echo tri-ready
```

使用返回的任务 ID 检查状态和日志。验收结果应为 `done`、退出码零、输出中有 `tri-ready`，确认节点调度和输出可见性。调整可分配容量时，修改对应客户端的环境配置，在选定维护时段重启该客户端，再核对上报容量和已有任务的 attempt。请求超过任何节点可用容量的任务会继续等待。

开发测试将 socket、服务地址、数据库、数据、scratch、构建/缓存和证据路径配置到隔离测试环境。本仓库所有测试文件位于 `local_debug/`。使用独立连接地址和节点身份，检查任务单元退出后停止并删除测试服务。

### 升级、备份与 CoRAgent 接入

升级前记录活跃任务及 attempt。使用 SQLite backup API 获取一致备份，或停服务端后离线备份并保留 SQLite 附属文件状态。同时保存配置与程序版本。每次请求会检查协议兼容性，因此协调服务端与客户端升级。重启后检查节点注册、已有 attempt 和诊断任务。回退时核对旧程序与数据库的兼容性；恢复历史数据库前需要核对快照之后启动的任务。

CoRAgent Job 接入和逐节点软件验收见[批处理调度器](../packs/batch-schedulers/batch-schedulers/references/tri.zh-CN.md)。

### 历史保留

用户要求维护历史时，选择保留期限，先收集仍需使用的 Job 输出与回执。`tri admin clean --json --older-than SECONDS`（需管理员权限）删除较旧的终态记录，默认期限为 30 天。清理同时删除幂等回执与执行历史，此后重试已清理请求可能生成新任务；未确认的取消及未解决的 `unknown` attempt 不会被清理。保留窗口应覆盖工作流恢复和重试需求；`--all` 用于明确选定的全部终态历史删除。

取消或节点失联时核对 `cancel_confirmed`、`recovery_pending` 和 `completion_reason`。租约到期会保留资源并隔离节点，不能证明进程停止；确认停止前不得视为终态，无法自动恢复时由管理员执行 `tri admin confirm-stopped`。
