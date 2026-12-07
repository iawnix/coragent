# 插件 Core 服务 API

Durable 插件工具通过 `api.coragent.core` 使用当前会话的研究、材料、作业和任务能力。
Skill 仍指导 Agent 调用同一组公共工具；Skill 正文本身不执行回调。
此接口不需要插件导入 Core 源码、打开数据库或维护另一套任务状态。

## 使用

```js
export default host => ({
  tools: [{
    name: 'inspect_research', description: 'Read current research and task',
    parameters: {type: 'object', properties: {}, additionalProperties: false},
    metadata: {effect: 'read'},
    async execute(_args, api) {
      const core = api.coragent.core;
      const research = await core.call('research_read', {}, {key: 'research'});
      const task = await core.call('task_read', {}, {key: 'task'});
      return {content: [...research.content, ...task.content],
        details: {result: {workspace: core.workspace, task: task.details.result}}};
    },
  }],
});
```

`host.coreApiVersion` 与 `core.version` 当前均为 `1`。`core.workspace` 是只读的
`workspace_id`、`workspace_root`、`session_id`；不提供创建、切换或重新初始化工作区的权限。
`core.commands` 列出可调用的命令。参数沿用[公共工具合同](../contracts/commands/public-tools.zh-CN.md)，
没有另一份插件专用业务 schema。TypeScript 接口位于 `apps/agent/plugins/core-services.d.mts`。

| 能力 | 命令 |
| --- | --- |
| 研究记忆 | `research_read`、`research_search`、`research_create`、`research_update`、`research_result` |
| 固定材料 | `artifact_create`、`artifact_register`、`artifact_read` |
| 计算作业 | `job_start`、`job_status`、`job_logs`、`job_collect`、`job_cancel`、`job_probe`、`job_platforms`、`job_resources`、`job_reconcile` |
| 持续任务 | `task_begin`、`task_read`、`task_update` |

`call` 成功返回现有工具结果 `{content, details}`，业务数据在 `details.result`。
保留 `content` 中的分页、省略和查询建议；不能将省略结果当作完整研究读取。
失败抛出带 `toolEnvelope` 的错误，其中包含命令、调用 ID、失败类别、操作结果是否确定与重试信息。
服务不自动重试失败调用。

## 调用身份与生命周期

每次调用必须提供 `{key}`，由插件代码选择稳定的逻辑步骤名称，长度 1–128，允许字母、数字、
点、下划线、冒号和连字符，首字符为字母或数字。例如 `read-input`、`publish-result`。
同一个外层工具执行中，同 key、同命令与同参数复用原响应或错误，不重复执行；不同参数复用 key 会被拒绝。
需要重新观察最新状态时使用新 key。不同 key 的调用顺序执行，返回的数据副本互不影响。

内部调用 ID 从插件身份、版本摘要、外层操作身份和 key 派生。Task 与 Research 写入沿用
原有幂等回执和版本检查；Job 提交沿用原有请求身份及准备文件合同。key 不替代 Job 的业务请求 ID。
新一次模型工具调用是新操作；不得把再次调用当作不确定外部写入的安全重试。

服务仅在 Durable 工具的 `execute` 期间提供。所有调用都应 `await`；工具返回或抛错后关闭服务，
等待已经开始的调用结束，并拒绝尚未开始的排队调用。保留引用后从计时器、其它工具、hook 或
`dispose` 调用会被拒绝。进程工具和 MCP 没有此 JavaScript 对象或反向 RPC；需要组合 Core 操作时，
使用 Durable 工具，或由 Agent 按 Skill 调用公共工具。

## 策略与恢复

- `effect: read` 的插件工具只能调用读取类命令。需要研究、材料、作业或任务写入的工具声明
  `effect: external_write`，沿用外层工具不自动重放的规则。
- 参数严格使用公共 schema；工作区和会话身份由宿主提供。Research 写入、Task 用户来源和
  修订号、Job 任务绑定、执行限额和完成验收都继续走原实现。
- 每个内部调用重新检查当前任务限制及 Core/插件的工具准入规则，继承取消信号。插件不能
  通过这个 API 直接把任务改成 completed，必须使用正常的 `task_update` 验收流程。
- 成功的证据和 Job 结果通过现有任务观察入口记录进展。内部调用的键、命令、调用 ID 和
  结果／错误 envelope 保存在外层结果的 `details.core_calls`，失败时位于错误详情中。
- 内部调用不是新的 Pi ToolTask，不单独触发完整 ToolTask hook 生命周期；外层工具仍由 Pi 执行。
  一组调用不构成跨模块原子事务。进程崩溃可能发生在业务提交与外层回执保存之间，恢复时
  应读取既有业务回执核对，不保证任意外部副作用恰好执行一次。

本 API 规范受信插件的访问方式，不把进程内 JavaScript 变成系统沙箱。
插件事件订阅、任意 Brief 修改以及新的验收器注册协议不属于本版本。


## 公共 Python 适配接口（v1）

控制端插件脚本可使用 `research_agent.public`，`API_VERSION = 1`：

- `public.plugins.invoke_plugin_command(plugin_id, command, request, workspace=Path(...))`
  只解析会话固定版本的已声明命令；会话外使用当前启用版本。命令名携带协议版本，
  stdin/stdout 传输 JSON。`PluginCommandError.payload` 保留结构化失败信息；中断或
  无效响应要求核对状态，不自动重试。
- email 声明 `email_v1`，接受 `{action, root, ...}`：`check`、带 `message` 的
  `prepare`、带 `request_file` 的 `send`、带 `receipt_ref` 的 `status`。
  chemical 保留报告清单与事件校验；email 负责通用邮件校验、SMTP 和交付回执。
  不再猜测源码目录或导入对方私有库。
- `public.record_delivery_evidence(root, receipt, title=..., receipt_ref=..., identity=...)`
  幂等记录交付事实，返回待修复的投影错误；不会发送邮件。
- `public.execution.settings_from_config`、`resolve_target`、`accept` 与
  `verify(config, package, directory, target, nodes, timeout, workers=4)` 提供有效配置和
  节点验收。通过安装包拥有的公共 JSON 适配入口使用普通 Job，独立候选配置验证后
  删除凭据文件，不修改活动配置。

这些控制端接口使用调用进程的操作系统权限，不替代调用期的 `api.coragent.core`
权限与 Task 准入检查。插件不应导入 Core 实现模块、安装器私有模块或其他插件私有库。
