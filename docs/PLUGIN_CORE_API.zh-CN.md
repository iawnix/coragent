# 插件 Core API（v1）

CoRAgent 明确区分 **计算节点执行器**、**独立进程适配器**、**控制端 Python 脚本** 与 **会话内 JS Durable 工具**。插件应选择满足需求的最小接口层，禁止导入 Core 内部实现模块或其他插件的私有库。

## 扩展接入层决策表

| 插件组件形态 | 运行位置 | 应使用的 Core API | 契约边界 |
| --- | --- | --- | --- |
| 领域 Skill + 计算节点执行器（`SKILL.md`、`execution.json`、计算脚本） | 隔离科学环境 / HPC 计算节点 | **无**（必须与 Core 零耦合） | 文件 + CLI 参数；产物由 `job_collect` 收集 |
| 进程 Tool / 调度适配器 / 资源 Provider（`tools`、`adapters`、`providers`） | 宿主短生命周期子进程 | **无**（不提供反向 RPC） | `stdin` / `stdout` 版本化 JSON 协议 |
| 控制端 Python 命令 / 验收脚本（`commands`） | 宿主控制端 Python 进程 | **`research_agent.public`**（`API_VERSION = 1`） | 仅限下文显式 `__all__` 导出符号 |
| 会话内组合工具（JS Durable 扩展） | Node Host 会话进程内 | **`api.coragent.core`**（`coreApiVersion = 1`） | 受权限与 Task 约束的公共工具调度（`call`） |

英文版见 [PLUGIN_CORE_API.md](PLUGIN_CORE_API.md)，可安装示例见 [example extension](../examples/plugins/tools/extension.mjs)。

---

## 1. 会话内 Core 服务 API（`api.coragent.core`，JS v1）

Durable 插件工具通过 `api.coragent.core` 在当前会话的研究、材料、作业和任务边界内组合调用公共工具。Skill 正文指导 Agent 调用同一组公共工具，本身不执行回调。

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

`host.coreApiVersion` 与 `core.version` 均为 `1`。`core.workspace` 是只读的 `workspace_id`、`workspace_root`、`session_id`，不提供创建、切换或重新初始化工作区的权限。`core.commands` 列出可调用的公共命令（参数沿用 [公共工具合同](../contracts/commands/public-tools.zh-CN.md)，TypeScript 定义位于 `apps/agent/plugins/core-services.d.mts`）：

| 能力 | 命令 |
| --- | --- |
| 研究记忆 | `research_read`、`research_search`、`research_create`、`research_update`、`research_result` |
| 固定材料 | `artifact_create`、`artifact_register`、`artifact_read` |
| 计算作业 | `job_start`、`job_status`、`job_logs`、`job_collect`、`job_cancel`、`job_probe`、`job_platforms`、`job_resources`、`job_reconcile` |
| 持续任务 | `task_begin`、`task_read`、`task_update` |

`call` 成功返回现有工具结果 `{content, details}`，业务数据在 `details.result`；须保留 `content` 中的分页、省略与查询提示。失败抛出带 `toolEnvelope` 的错误，且服务不自动重试失败调用。

### 调用身份、生命周期与策略

- 每次调用必须提供稳定的 `{key}`（长度 1–128，字母/数字开头，允许 `.`、`_`、`:`、`-`）。同一次外层工具调用中，同 key 同命令同参数复用原结果或错误，换参数复用会被拒绝；需重新观察最新状态时使用新 key。
- 不同 key 的调用顺序执行并返回独立副本。内部调用 ID 由插件身份、版本摘要、外层操作身份和 key 派生，Task/Research 幂等回执与 Job 请求身份保持原规则。
- 所有调用必须 `await`；服务仅在 Durable 工具 `execute` 期间有效，返回或抛错后即关闭，禁止在计时器、hook 或 `dispose` 中复用。进程工具与 MCP 无此对象或反向 RPC。
- `effect: 'read'` 工具只能调用读取命令；写入工具须声明 `effect: 'external_write'` 且不自动重放。每次内部调用都会执行完整参数校验、Task 限制与准入检查并继承取消信号；插件只能通过 `task_update` 提议完成任务，不能直接改写任务状态。
- 内部调用审计记录保存在外层结果的 `details.core_calls`（或错误详情）中。一组调用不构成跨模块原子事务，崩溃后须按业务回执核对；本 API 规范受信进程内插件访问，不构成操作系统沙箱。

---

## 2. 控制端 Python 适配 API（`research_agent.public`，v1）

宿主控制端 Python 插件脚本**只能**导入 `research_agent.public`（`API_VERSION = 1`）中通过 `__all__` 显式导出的稳定符号；计算节点执行器与调度适配器禁止导入 `research_agent`。

| 模块 | 定型 `__all__` 导出 | 用途 |
| --- | --- | --- |
| `research_agent.public` | `API_VERSION`、`record_delivery_evidence` | 幂等记录外部交付事实（默认标题 `"External delivery"`），返回待修复投影错误；绝不执行实际发送。 |
| `research_agent.public.plugins` | `PluginCommandError`、`resolve_command`、`invoke_plugin_command` | 按会话锁定版本解析并单次调用插件声明的 JSON 命令（`stdin` → `stdout`，如 `service_v1`），自动清理宿主敏感环境变量并限制输出体积，不自动重试副作用。 |
| `research_agent.public.execution` | `settings_from_config`、`resolve_target`、`accept`、`verify_nodes` | 读取生效执行配置、解析计算目标、调用安装包公共验收入口，以及通过临时私有配置并发验收显式指定的计算节点（由调用方传入 `node_env_var`、`schema_version` 与可选 `expected_executor`，验收后自动删除临时凭据，不修改活动配置）。 |

### v1 稳定与防膨胀策略

- `api.coragent.core` 与 `research_agent.public` 均已定型在 **v1**，严格保持领域与插件无关：Core 禁止硬编码任何特定插件的协议、调度器名或业务默认文案。
- `backend/src/research_agent/public/` 下每个模块必须声明显式 `__all__`，由 [lint_architecture.py](../tools/lint_architecture.py) 在静态检查中强制校验导出边界与零插件泄漏。
- 控制端 Python API 使用调用进程的操作系统权限，不替代会话内 `api.coragent.core` 的权限与 Task 准入检查。
- 业务事件订阅、任意 Brief 修改、子进程反向 RPC 以及新的验收器注册协议不属于 v1 范围。
