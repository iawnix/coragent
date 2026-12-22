# Agent 委托接口

[English](AGENT_DELEGATION.md) | 简体中文

其它 Agent 可以通过 `coragent agent` 委托 CoRAgent 工作。接口复用安装级 Host 和
Pi durable，不启动终端、不需要本地 Pi UI 依赖，也不建立第二份任务数据库。
这是 CoRAgent 的 JSON CLI，尚不是标准 A2A 协议或 MCP Server。

## 提交与追踪

先完成正常安装及模型配置。在调用方持久保存一个唯一的 `request-id`，再提交：

```bash
coragent agent submit --workspace reaction-a --request-id study-001 \
  --text '研究工作区中的反应路径，保存报告并说明证据与局限。'

coragent agent status --workspace reaction-a --request-id study-001
coragent agent result --workspace reaction-a --request-id study-001

# 通过一次 Host RPC 查看 fleet（可选任务状态过滤和 usage）
coragent agent list --states waiting --include-usage
```

`submit` 只等待输入接纳，立即返回 JSON。长文本可通过 `--stdin` 输入，不能与
`--text` 同用。调用方应使用进程参数数组传参，不要把模型生成的文本拼接成 shell 命令。

正常命令的 stdout 恰好包含一行 JSON，协议标识为 `coragent-delegation/1`；
`ok: true` 表示本次操作成功，不表示研究成功。退出码 0 表示操作成功，1 表示运行失败，
2 表示参数错误。`--help` 输出普通帮助文本。失败返回 `error.code`、`message`、`retryable`；
连接已建立后的错误也尽可能包含委托 `handle`。安装启动失败可能没有 handle。

`handle` 包含 `workspace_id`、调用方的 `request_id` 和确定性的 `session_id`。
每个工作区／委托键对应一个独立持久会话，不会附着到最近的人类会话；工作区的文件和
Research Memory 仍然共享。需要文件隔离时使用不同工作区。不要删除仍需恢复的会话或工作区。

同一个委托重复 `submit` 会使用同一个会话和同一份 Pi 输入回执；同键但不同文本会被拒绝。
网络断线或响应丢失后，用原参数重试，或先调用 `status`。不要自动换新键。
`--timeout-ms` 默认 30000，范围 1–2147483647，是每次 Host RPC 超时，不是研究任务期限；
客户端退出或超时不会取消后台任务。Host 返回 `request_uncertain` 时应查询状态并排查启动问题，
不要无条件循环重试。CLI 不自动重试任何写操作。

## 状态与结果

`status` 返回：

- `input`：初始输入的持久回执；指定 `--message-id` 可查询对应补充输入。
- `overview`：当前研究任务、等待作业、自动继续和执行状态。
- `tasks`：本委托会话中的任务分页，含 ID、版本和状态。用 `--limit 1..100` 和返回的
  `next_cursor` 作为下一次 `--cursor` 继续读取。

**`input.state: completed` 只说明这次输入已处理。** 研究任务可能仍是 `active`、
`waiting`、`paused`、`blocked` 或 `completing`。需要补充信息时查看 `overview.task`
的 `block_kind`、`reason` 和 `resume_when`。普通问答可能不会创建研究任务。

从 status 取得 `user_task_id` 后读取完整研究记录：

```bash
coragent agent result --workspace reaction-a --request-id study-001 --task-id TASK_ID
```

`result` 返回 `input`、会话中的公开 assistant 文本 `messages` 和可选的完整 `task`、
`research`、`session_job_ids`。不返回思考内容和工具输出。消息是会话记录，并非全部属于指定
任务，也不能单凭最新一句话判断研究完成。任务的 `progress`、`completion`、证据引用及研究
快照提供报告／材料线索；远端材料保留远端工作区引用，下载使用现有 [Files API](../contracts/files/README.md)。

指定任务时，`task_finished` 对 `completed`、`partial`、`cancelled` 为 true，
`task_succeeded` 仅对 `completed` 为 true；未指定任务时两个字段都为 null。
任务缺失、查询失败会报错，不降级成“已完成”。状态和记录是依次读取的观察值，不是原子快照。

消息在 Worker 内、IPC 传输前分页，每页不超过 512 KiB，默认最多 50 个片段，
可用 `--limit`（1–100）调整。将 `next_cursor` 作为下一页的 `--cursor`，直到返回 null。
超长消息会跨页；相同 `entry_id` 的片段按 `offset`（UTF-16 单元）顺序拼接，
`complete` 表示消息是否完整。保存 `last_entry`，用 `--after-entry` 追踪后续新消息。
`next_after_entry` 只记录已经完整返回的条目，消息尚未读完时不能代替游标。
任务列表和消息使用不同游标。消息被修改或压缩会返回 `message_page_changed`，
应从最后完整拼接的条目重新读取。仅返回助手公开文字。指定任务及研究记录属于另外的查询，
仍遵循原有传输大小限制。

回执保留、监控容量、恢复及等待超时与执行取消的区别，见[运行时策略](RUNTIME_POLICIES.zh-CN.md)。

## 补充与取消

```bash
coragent agent reply --workspace reaction-a --request-id study-001 \
  --message-id reply-001 --text '采用方法 A，并补充误差分析。'

coragent agent cancel --workspace reaction-a --request-id study-001 \
  --task-id TASK_ID --message-id cancel-001 --expected-revision 7 --jobs keep
```

每次新的 reply 使用新的 `message-id`，同一次补充的重试复用原 ID 和文本。
补充消息通过主会话排队输入，不是独立 `/btw`；它本身也不承诺恢复显式暂停的任务。
暂停／恢复可通过已有 Monitor API 操作。

取消必须指定 status/result 中读取到的任务 ID、当前 `revision`，以及 `--jobs keep`
（保留计算）或 `--jobs cancel`（请求取消关联计算）。取消操作也需要稳定 `message-id`。
版本冲突需要重新读取状态，并在确认新状态后使用新的取消消息 ID；CLI 不自动覆盖冲突。
取消响应不证明所有外部进程已经停止，应检查返回的作业观察结果。任务尚未注册时没有可取消的
task ID，可使用现有会话暂停接口停止当前输入。

## 操作已有会话

从 `agent list` 取工作区与会话 ID，TUI 创建的历史会话也可以直接使用。下面用
`jq` 列出 ID 对，再把 `ws` 和 `sid` 设为要操作的那一对。

```bash
coragent agent list --workspace reaction-a |
  jq -r '.workspaces[] | .workspace_id as $w | .sessions[] | [$w, .session_id] | @tsv'
ws=reaction-a
sid=SESSION_ID
coragent session send --workspace "$ws" --session-id "$sid" --message-id note-001 --text '采用方法 A。'
coragent session receipt --workspace "$ws" --session-id "$sid" --message-id note-001
coragent session status --workspace "$ws" --session-id "$sid"
# 需要打断已查看的轮次时，填入 status 返回的非空 turn_id。
coragent session interrupt --workspace "$ws" --session-id "$sid" --turn-id TURN_ID --request-id stop-001
```

`status` 读取会话摘要，休眠 Worker 保持休眠。返回字段包括 `online`、`hibernated`、
`is_streaming` 和 `turn_id`（空闲时为 `null`）。`send` 支持 `--text` 或 `--stdin`，
会话忙时补充消息排队。重试时复用同一消息 ID 和文本，成功回执表示输入已接纳。
`interrupt` 请求打断指定轮次，并暂停当前用户任务（若有）。重试同一次中断时复用
请求 ID。若观察到的轮次已经结束，新的中断请求会返回 `turn_not_active`，下一轮继续运行。

会话命令输出单行 `coragent-session-cli/1` JSON，含 `ok` 和 `operation`。
写操作成功时含 Host 的 `receipt`。退出码 0 表示成功，1 表示运行失败或 Host 拒绝，2 表示参数错误。

发送响应丢失后用 `receipt` 查询。查询成功且 `receipt.state == "not_found"` 表示此刻未看到接纳记录。重试原消息时复用同一消息 ID 和文本。

## 远端与嵌入调用

所有操作支持现有 SSH 参数：

```bash
coragent agent status --workspace reaction-a --request-id study-001 \
  --remote-host compute --remote-host-socket /ABS/host.sock \
  --remote-proxy-path /ABS/apps/agent/transport/ssh.mjs
```

这使用同一条 Host RPC 连接，不创建本地研究工作区。运行身份沿用安装和 SSH 的权限，
没有新增 Agent 身份认证或权限隔离。远端连接参数（`--remote-host`、`--remote-host-socket`、
`--remote-proxy-path`、`--ssh-config`、`--ssh-option`）属于特权运维参数，严禁直接传入
不可信或模型生成的文本。查询不调用模型；submit/reply 进入正常模型执行流程。

Node 调用方可复用 `apps/agent/delegation/client.mjs` 中的
`createDelegationClient((method, params) => peer.request(method, params))`，调用
`execute(operation, params)`；参数采用下划线字段，`--workspace` 对应 `workspace_id`。
连接可用现有 `connectHost` / `connectHostSsh` 创建，由调用方关闭。
CLI 负责 JSON 错误封装；模块在失败时抛出带 `code` 的异常。

该模块为未来 MCP 或标准 A2A 适配提供复用入口；任务执行、恢复与计算管理仍由 Host/Pi 负责。
