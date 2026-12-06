# CoRAgent 扩展架构实施方案

状态：已实现统一解析、Skill/进程 Tool/Durable/MCP 加载、通用资源 Provider、调度适配绑定、独立归档分发和显式版本回收（`install.sh plugin gc [--dry-run]`）。
使用方式见 [可安装扩展](EXTENSIONS.zh-CN.md)。下文保留设计边界与验收目标；不会在后台自动删除历史版本。

## 目标与边界

CoRAgent 是基于 Pi Durable 的研究应用。Pi 负责 Agent 执行与运行任务恢复；
CoRAgent 负责应用宿主、研究任务、证据、计算 Job 及其外部资源归属；插件提供具体能力。
新增调度器、领域 Skill 或外部集成，不应修改 Core、主安装器或主卸载器。

| 层次 | 所有权 |
| --- | --- |
| Pi / Pi Durable | Harness、模型与工具执行、Registry、Extension、Hook、运行任务持久化 |
| CoRAgent 宿主 | Host、Worker、会话路由、身份与操作上下文、配置及扩展选择 |
| CoRAgent 研究核心 | Task、Research Memory、Artifact、Job、计算目标与资源归属 |
| 可安装扩展 | 化学方法、调度适配、环境配方、邮件、托管服务和其他集成 |

沿用现有 Task、Job、Artifact 和权限边界，不增加第二套 Agent 循环或 Job 状态机。
Pi Coding Agent 的 ExtensionAPI 与 Pi Durable 的 Extension 不相同；本应用先支持
明确声明的 Durable 扩展入口，不承诺直接加载任意 Pi CLI 扩展。

## 采用成熟格式与运行机制

- Skill 使用标准 `SKILL.md`，保留 scripts、references、assets；纯 Skill 无需编写 SDK 代码。
- 分发清单采用 Agent Plugins 1.0 的根 `plugin.json`；CoRAgent 声明位于 `extensions.org.coragent`。
  不接受旧的 `coragent-plugin/1` 格式。
- MCP 作为外部工具服务的标准接入方式；本机短命令可使用显式声明的进程适配器。
- 工具、Hook 与提示词 section 注册到 Pi Durable；运行任务、取消与重放沿用其机制及现有 CoRAgent 调用边界。
- 安装来源、版本锁定和资源声明借鉴 Pi Package。包分发能力与 Durable 运行 API 分开适配。

不保留旧 manifest、旧专用 CLI 或旧目录发现的兼容分支。切换时原子更新宿主与官方插件。
旧格式的活动外部资源须在切换前完成核对和退役；不能用删除旧格式支持来删除实际计算或服务。

## 单一解析结果，多种能力消费者

加载链为：显式安装来源 → 校验清单与资源 → 解析依赖和配置要求 → 固定版本选择 →
生成能力快照 → 按能力类型注册。

安装管理器维护唯一的选择与解析策略，产出带版本和摘要的能力快照。
Node Worker 和 Python Job/环境管理读取同一解析结果；消费端仍检查格式、资源归属及摘要，
但不各自重新实现来源优先级、依赖选择和插件发现规则。此快照是资源描述，不是第二个运行时 Registry。
开发目录也经同一解析流程形成明确快照，不作为已安装能力缺失时的隐式回退。

| 能力 | 消费方式 |
| --- | --- |
| Skill | 加载名称、描述、身份和资源位置；选择后读取全文；脚本不自动注册为工具 |
| Tool / MCP | 转为 Durable 工具，统一输入输出、身份、超时、取消和副作用策略 |
| Hook / Command | 仅接入宿主明确支持的事件和命令接口；Hook 无权覆盖宿主最终准入结果 |
| Execution Provider | 接入现有外部 Job 协议，负责原生提交、状态转换、取消与恢复 |
| Environment Provider | 声明环境配方及规划、准备、探测、移除入口 |
| Managed Resource Provider | 管理持久服务或资源实例，提供创建、检查、核对和销毁入口 |

已接入 Skill、进程 Tool、Durable 扩展、MCP、管理命令、调度适配和通用资源 Provider。
环境配方可保持声明式，不要求每个配方都实现一套可执行 Provider。
Provider 负责具体系统操作，通用管理器负责操作身份、实例归属和恢复记录。

## 明确宿主上下文

调用上下文包括 workspace/session/task/operation 身份、插件 ID 与版本摘要、取消信号，
以及资源、配置、凭据和日志访问接口。模型参数不能覆盖这些宿主字段。

- 包内资源按固定版本和相对路径解析，禁止猜测 `packs/`、`backend/src` 或安装层级。
- 跨插件能力通过声明的依赖和能力 ID 解析，不拼接相邻目录。
- 配置独立于不可变插件代码；能力快照只保存配置引用或版本身份，不写入凭据。
- 凭据仅向获准的操作提供；配置校验允许的凭据来源必须与实际调用适配器一致。
- 调用运行环境显式解析，包括解释器、依赖及执行位置；不隐式借用 Core 的科学软件环境。
- 进程适配、MCP 和进程内扩展具有不同执行边界。进程内扩展须显式信任，接口封装不代表操作系统隔离。

## 三种生命周期

| 生命周期 | 操作及约束 |
| --- | --- |
| 插件包 | 安装、选择版本、更新、启用、停用、移除、显式无引用版本回收（`plugin gc`） |
| 会话扩展 | 加载、注册、切换、释放连接/进程/计时器 |
| 外部资源 | 规划、创建、检查、核对、停止接收新工作、销毁 |

安装包和注册扩展不自动部署队列或启动远端服务。
新会话使用当前能力选择；已有会话以私有绑定文件保留插件版本和实际接口，Worker 重启严格恢复原绑定。缺失版本或接口变化会阻止该会话恢复，不自动迁移。
Pi Registry 支持更新，不意味着 CoRAgent 的活动计算可以立即换用新版本。

Job 与托管资源持久记录 provider ID、插件摘要、执行主机、实例 ID、操作 ID 和恢复所需引用。
停用插件阻止新业务调用和新资源创建；已存在资源的查询、取消、收集与清理通过专门的恢复路径，
使用原来固定的版本，且仍服从当前操作授权。恢复路径不重新开放全部插件工具。
显式版本回收（`install.sh plugin gc [--dry-run]`）会检查插件选择器、持久化会话、托管资源及工作区 Job `adapter_pin` 的引用，遇到损坏记录 fail-closed；不会在后台自动删除历史版本。
Core 卸载调用通用资源退役协议；无法完成退役时报告具体实例，保留所有权记录和维护入口。

## 分步实施与验收

### M1：最小扩展闭环

交付清单 schema、统一解析结果、宿主上下文和 Pi Durable 适配。
收敛 `foundation/plugins.py`、`resources/plugins.mjs`、`resources/skills.mjs` 与 `plugins/tools.mjs`
之间的职责；安装管理仍由明确的单一入口维护。

使用任意命名的测试插件，包含一个 Skill、一个本机 Tool、一项配置和一个包内资源。
从独立归档安装到不同目录，验证发现、按需读取、工具调用、禁用、重新加载及移除。
启动时不执行安装操作；插件损坏只使其能力不可用。零插件 Core 必须正常启动。

### M2：长期资源与 Qrun

先通过确定性假 Provider 验证实例归属、崩溃恢复和版本引用，再迁移 Qrun 管理实现。
删除 Core 中的 Qrun 专用参数、规划、安装、回滚和卸载分支，改用通用 Provider 调用。
保留现有 Qrun 对运行任务、取消、服务清理和账本的语义。

验收：显式安装根目录决定插件选择；并列安装互不串用；更新/停用插件后旧 Job 仍能
查询、取消和收集；托管服务可独立退役；无活动引用前不能删除维护所需版本。

### M3：迁移其余能力并补齐 MCP

- TRI、PBS、Torque、Slurm：执行适配器、操作 Skill、诊断和验收命令均由插件贡献。
- Email：验证真实工具调用边界中的配置、凭据传递和不确定发送结果处理。
- chemical：执行目录、验证器、环境配方、资源引用和 Skill 依赖全部从能力快照解析。
- MCP：复用可用标准客户端与 Durable 工具注册，验证连接关闭、取消、命名冲突和配置更新。
- 移除旧目录自动发现和专用入口；更新所有使用示例。MCP 与本机工具共用宿主调用上下文。

### M4：独立发布与架构验收

对 Core 和各插件分别构建发行物；测试环境中不提供源码 `packs/` 回退。
覆盖安装、调用、升级、重启恢复、禁用、移除和资源退役；历史版本保留以保障恢复。
架构检查应检查层间依赖及所有能力声明，避免仅针对 TRI 等已知名称建立黑名单。

所有测试遵循仓库 AGENTS.md：经测试运行器使用本地确定性模型和假凭据，
材料留在 `local_debug/`，验证结束清理进程与服务。远程真实环境另行验收。

完成标准：新增任意命名的调度器或外部集成只增加插件和相应契约测试，
无需修改 Core、主安装器、主卸载器或 Agent 执行循环。

## 参考

- [Codex Skills](https://developers.openai.com/codex/skills/)
- [Codex 插件格式与 Agent Plugins](https://developers.openai.com/codex/plugins/build/)
- [Claude Code 官方插件结构](https://github.com/anthropics/claude-code/tree/main/plugins)
- [当前锁定 Pi 的 Package 文档](https://github.com/earendil-works/pi/blob/4a080252f06caf63a525d7873c5d94d3c23887e0/packages/coding-agent/docs/packages.md)
- [当前锁定 Pi Durable](https://github.com/earendil-works/pi/blob/4a080252f06caf63a525d7873c5d94d3c23887e0/packages/durable/README.md)
