# 将 TRI 接入 CoRAgent Job

## 内容

- [Handler 环境](#handler-环境)
- [资源与状态处理](#资源与状态处理)
- [提交与诊断](#提交与诊断)
- [按计算节点和后端验收](#按计算节点和后端验收)

将随附的 [tri.py](../scripts/tri.py) 配置为 `executor="tri"` 调度入口的 handler。
提交主机需要 Python 3 和统一 `tri` 命令（`tri sub`、`tri ls`、`tri show`、`tri cancel`）。
脚本从 stdin 读取一个 JSON 请求，向 stdout 输出一个统一 JSON 响应，支持
`probe`、`submit`、`status`、`cancel` 和 `recover`。

CoRAgent 与 TRI 位于同一登录节点时，平台使用 `transport="local"`，
`storage.work_root` 指向与计算节点共享的持久目录。调度入口的 `handler`
指定提交端 Python 和本脚本的安装绝对路径。完整配置见[目标配置与协议](../../../../docs/EXTERNAL_JOBS.zh-CN.md)。
研究计算继续通过 `job_start`、`job_status`、`job_reconcile` 和 `job_collect` 管理。

原生任务状态、取消确认和日志检查见[TRI 任务诊断](tri-diagnosis.zh-CN.md)；服务端与节点部署见[TRI 运维](../../../../docs/TRI_OPERATIONS.zh-CN.md)。

## Handler 环境

在调度入口的 `handler_environment` 中按需设置：

| 变量 | 用途 |
| --- | --- |
| `TRI_SOCKET` | 本地 `tri-server` Unix socket（默认依次检查 `$XDG_RUNTIME_DIR/tri/server.sock`、`/run/user/<uid>/tri/server.sock`、`/run/tri/server.sock`；CLI 通过 `SO_PEERCRED` 认证） |
| `CORAGENT_TRI` | `tri` 不在 PATH 时指定绝对路径（旧版 `CORAGENT_TRI_SUB`/`CORAGENT_TRI_STAT`/`CORAGENT_TRI_DEL` 仅作兼容保留） |
| `CORAGENT_TRI_NODE` | 可选的固定计算节点名，未指定时由 TRI 选择 |

在 TriQueue 协议 v4 中，CLI 命令只通过本地服务端 Unix socket 连接并用 `SO_PEERCRED` 认证，TCP 端口仅用于计算节点 RPC。远程提交时，通过 `transport="ssh"` 在 `tri-server` 主机上运行同一个 handler，并配置该主机上的 socket 和路径；Job 协议及辅助脚本保持一致。

## 资源与状态处理

`resources.cpus`、`memory_mb`、`gpus` 分别转换为 `--cpu`、`--mem`、`--gpu`，
Job 的有效运行时限转换为 `--timeout`。TRI 按节点和资源分配任务，无需 PBS/Slurm
式的队列选择。`probe` 期间会将 `tri node --json` 的节点状态归一化为逐节点
`capacity`/`reserved`/`free` 观测（`placement_scope="per_node"`、`memory_enforcement="cgroup"`），
供 `job_resources` 与 `automatic_placement` 使用。运行脚本在共享工作目录中执行，计算进程日志写入
`logs/stdout.log` 和 `logs/stderr.log`，TRI 自身的任务日志写入
`logs/scheduler.stdout` 和 `logs/scheduler.stderr`（均可通过 `job_logs` 读取）。

新提交时，handler 在提交主机计算暂存入口脚本的哈希，将预期哈希和校验命令一起
写入 TRI 的原生任务 argv。分配节点上的入口文件缺失或字节不一致时，先以退出码 125
和 `CORAGENT_EXECUTION_ERROR=execution_script_changed` 拒绝，不执行该文件。
入口还在计算前核对声明输入文件；输入变化或缺失会报
`CORAGENT_INPUT_ERROR=staged_input_changed`。因此同路径上的旧文件不会悄悄运行另一项
计算；这些检查不修复挂载差异，也不负责 TRI 节点间的文件传输。

提交将 Job 的稳定请求身份同时作为 `--request-id` 和 `--external-id`。
恢复使用 `tri show --external-id` 查找原任务。脚本将 `wait` 转换为排队，
`run` 转换为运行，`unknown` 与 `lost` 转换为未知。任何 `recovery_pending=true`
（租约续期中断且节点被隔离）的记录都保持未知且未结束，资源持续保留，直到节点恢复核对或管理员通过
`tri admin confirm-stopped` 确认停止。运行中的取消请求保持待确认，直到 TRI
报告完成且 `cancel_confirmed=true`；租约到期后未确认的取消仍保持未知，继续核对原 attempt。

检查 handler 的连接而不提交计算时，将 `TRI_JOB_HANDLER` 设置为已安装脚本路径，
在配置好的环境中运行：

```bash
python3 "$TRI_JOB_HANDLER" <<'JSON'
{"schema_version":"coragent-external-job/1","action":"probe"}
JSON
```

设置 `storage.file_mode="shared"`，并将 `storage.work_root` 指向共享工作区父目录，即可直接在
工作区任务目录执行；本机和 SSH 提交均支持。默认 `storage.file_mode="staged"` 保留输入
传输与输出回收。共享检查由通用执行层负责，TRI handler 在原生命令中加入入口脚本
校验；两种模式使用同一个外部 Job 协议。

## 提交与诊断

TRI 成功提交回执必须包含 `driver="external"` 和非空 `scheduler_id`；本机 handler 成功运行不证明任务进入了 TRI 队列。

提交时原生 `invalid_request` 或 `permission_denied` 明确拒绝会保存为失败 Job，标记
`action_outcome=not_submitted`。响应丢失、`request_id_reused` 和
`external_id_conflict` 仍表示结果不确定，应先核对原 Job，再考虑替代计算。
保留原生错误码和可重试标记；可重试标记本身不代表可以再次提交。

提交和恢复响应必须匹配稳定外部身份；查询和取消还要核对原数字 ID。
身份不符保持未知，并阻止取消。TRI 当前仅支持按数字 ID 取消，因此核对与取消
无法组成原子操作；操作进行时不要重建或替换队列。

诊断分别显示实际观察到的节点、所属用户、`recovery_pending`、`lease_expires_at`、申请的 CPU/内存/GPU、有效内存和 swap 上限，以及
分配的 CPU/GPU 集合。申请量不能当成实际分配证据。`resource_failure` 区分
`memory_limit` 和 `resource_enforcement` 失败，普通命令失败时为空。固定
`CORAGENT_TRI_NODE` 的目标还会给出 `requested_node` 和 `node_match`，明确实际分配
是否一致。排队或挂起时，`wait_seconds` 表示距 TRI 的 `created_at` 的时间；时间戳
缺失仍为未知。该值接入已有 `queue_wait_seconds` Monitor 阈值，每个 Job 仅产生一次
排队超时事件，普通排队/运行变化不唤醒代理。运行中任务取消需完成证据及
`cancel_confirmed=true` 才视为终态；`recovery_pending=true` 或 `completion_reason=lease_expired` 不能证明进程已停止。

## 按计算节点和后端验收

登录主机环境探测通过，或一个自由调度的 Job 成功，不等于所有计算节点可用。
为配置了此 TRI handler 的目标显式运行验收入口。将 `CORAGENT_PYTHON` 设为
已安装 CoRAgent 运行环境的 Python，`CORAGENT_PACKAGE_ROOT` 设为软件包目录，
`TRI_ACCEPTANCE_DIR` 选择尚不存在的私有目录（仓库测试必须位于 `local_debug/`）：

```bash
"$CORAGENT_PYTHON" "$CORAGENT_PACKAGE_ROOT/packaging/coragent_packaging/installer/verify_tri_nodes.py" \
  --config "$HOME/.config/coragent/config.toml" \
  --package-root "$CORAGENT_PACKAGE_ROOT" --directory "$TRI_ACCEPTANCE_DIR" \
  --platform compute --scheduler-entry main --nodes '["fed1","fed2"]' --timeout 180
```

将目标和节点名替换为部署的准确名称。脚本通过私有配置副本设置
`CORAGENT_TRI_NODE`，提交有时间限制的验收 Job，不改动现用配置。
对带有软件包验收检查的后端，核验结果，并要求实际节点与指定节点相同。
`report.json` 逐节点记录已验证/未验证后端、实际节点和资源诊断。
未选择的节点仍未验证；缺少检查、检查失败、节点缺失或不匹配，均不能得到完整成功退出码。
这些检查证明环境就绪，不证明科学结果准确或计算性能达标。

成功后删除共享验收工作区和私有配置副本；失败时保留核对任务所需的工作区与配置。
取消操作有确认等待时限，尚未确认则保留证据。配置可能含连接凭据，相关文件应保持私有。
核心安装器不会自动执行这项集群验收。
