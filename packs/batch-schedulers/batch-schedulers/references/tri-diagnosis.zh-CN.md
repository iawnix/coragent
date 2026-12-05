# 任务诊断与恢复

## 定位同一个任务

CoRAgent Job 从回执的 `scheduler_id` 取得 TRI 数字任务 ID，并在 `tri-server` 所在主机上运行诊断命令。直接提交的任务使用 `tri sub --json` 返回的 ID。用 `tri show --json "$TRI_TASK_ID"`（以及 `--history` / `--events` 查看 attempt 历史和状态事件）查看状态、所属用户、节点、attempt、租约、`recovery_pending`、退出码、错误和日志路径，对照 `tri node --json`、`tri ls --all` 及同一时段的服务日志。

## 按现象排查

| 现象 | 检查与处理 |
| --- | --- |
| CLI 无法连接 | 检查 `TRI_SOCKET`（默认 `$XDG_RUNTIME_DIR/tri/server.sock`、`/run/user/<uid>/tri/server.sock` 或 `/run/tri/server.sock`）、socket 权限/所属组（`tri`）及 `tri-server` 状态。协议 v4 中 CLI 只通过本地 Unix socket（`SO_PEERCRED`）连接，不回退 TCP。 |
| 协议/Hello 不匹配 | 对比服务端、CLI、客户端构建身份，部署兼容的一组协议 v4 程序后重新查询。 |
| `wait` | 将请求的 CPU、内存、GPU、节点与在线且未隔离的节点容量、用户限额（`TRI_USER_MAX_CPUS`/`TRI_USER_MAX_GPUS`）及已分配资源比较，检查依赖任务 ID 和完成状态，按原因修正请求或恢复所需节点。 |
| `blocked` | 检查 `--after` 依赖，前置任务失败、取消或失联会阻塞后续任务。处理前置任务后检查后续记录，再安排替代工作。 |
| `run` 但输出很少 | 检查分配节点、attempt、任务单元和程序活动，核对 stdout/stderr 路径及程序缓冲。日志安静本身不足以定位故障。 |
| `unknown` | 租约续期中断（`recovery_pending=true`），资源持续保留且节点被隔离（`tri node` 显示 `hold`）。检查节点连通性、客户端心跳/TLS/令牌及实际任务单元；匹配心跳可恢复同一 attempt；若无法恢复，核实旧进程已停后由管理员执行 `tri admin confirm-stopped "$TRI_TASK_ID" --attempt "$ATTEMPT" --reason ...`（在 `--max-attempts` 允许时可加 `--retry`）。 |
| `fail` | 查看退出码、TRI 错误和 stderr；从任务单元日志检查启动、权限、程序路径、cgroup/OOM 错误（退出码 78 表示资源守卫强制校验失败），再检查应用自身日志。 |
| `timed_out` | 对比运行时间与原生超时限制，检查部分结果和 checkpoint，选择合适的续算方式或时限。 |
| `lost` | 执行结果不可得且管理员已确认旧执行停止（或旧版租约过期记录）。检查 `tri show "$TRI_TASK_ID" --history --events` 与输出后再决定是否安排替代任务。 |
| `done` 但文件缺失 | 对比 `--chdir`、输出路径、共享挂载和 scratch 回传。`tri log` 在 CLI 所在主机打开返回路径，因此该主机需要能读取文件。 |

## 资源与任务单元

计算节点上的任务单元名为 `tri-task-<id>-<attempt>`。使用返回的 ID/attempt，并在计算服务账户下执行：

```bash
systemctl --user status "$TRI_TASK_UNIT" --no-pager
journalctl --user -u "$TRI_TASK_UNIT" -n 100 --no-pager
```

CPU 分配使用 `AllowedCPUs`，GPU 使用可见性变量和设备规则。`--mem` 设置 `MemoryMax` 并关闭任务 swap。内存限制失败时，对比实际峰值、申请量和节点容量。`--timeout` 使用 `RuntimeMaxSec`，排查时与应用自身返回非零退出码区分。

节点客户端启动或重连时会核对任务单元并接管匹配的已有 attempt。租约到期会将任务置为 `unknown`（`recovery_pending=true`）并隔离节点，不会自动重复启动；`--max-attempts`（默认 `1`）用于限制确认旧执行已停后通过 `tri admin confirm-stopped --retry` 触发的显式重试次数。

## 提交身份、取消与日志

可重试提交使用在安装/工作流内唯一的 `--request-id`，需要按工作流查找时还可设置 `--external-id`。相同标识与相同任务规格返回已有任务；改变规格时使用新身份。按已知外部身份恢复查询：

```bash
tri show --json --external-id "$TRI_EXTERNAL_ID"
```

CoRAgent 管理的任务通过原 Job 执行 `job_reconcile`、`job_cancel` 和 `job_collect`。用户要求取消直接管理的 TRI 任务时：

```bash
tri cancel --json "$TRI_TASK_ID"
tri show --json "$TRI_TASK_ID"
```

取消记录可能先于运行进程退出出现，客户端通过心跳收到取消信息。检查 `cancel_confirmed`、`recovery_pending` 与 `completion_reason`；租约到期会保留资源并隔离节点，但不能证明进程已停止。核实节点任务单元停止、资源分配释放。节点不可达时，说明取消已记录、执行是否停止仍待确认；确认停止后由管理员使用 `tri admin confirm-stopped` 结案。

`tri log ID` 读取 stdout，`tri log --stderr ID` 读取 stderr，`-f`/`--follow` 交互跟随输出（`tri log` 不接受 `--json`）。未分别设置输出选项时，两者合并到任务目录下的 `tri-<id>.out`。输出/错误路径中的 `%j` 展开为任务 ID，相对路径按 `--chdir` 解析。

## Scratch

任务获得节点本地的 `TRI_SCRATCH`，`--scratch-cwd` 会让命令从该目录启动，原始目录保存在 `TRI_JOB_CWD`。将输入和可执行脚本暂存到节点可读位置，在任务退出前把最终输出/checkpoint 复制回持久任务目录。客户端会尽力清理 scratch，检查残留目录前先定位任务 attempt 和最终输出。

队列数据库历史清理与服务维护见[TRI 运维](../../../../docs/TRI_OPERATIONS.zh-CN.md)。
