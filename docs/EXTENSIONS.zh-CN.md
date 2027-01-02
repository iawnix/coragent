# 可安装扩展

[English](EXTENSIONS.md) | [实施架构](EXTENSION_ARCHITECTURE.zh-CN.md)

CoRAgent 是基于 Pi Durable 的研究应用：Pi 提供 Harness、Registry、模型循环和运行恢复；
CoRAgent 提供研究 Task、证据、Artifact、Job、调用身份和资源归属；插件提供领域与外部能力。
核心支持零插件启动。安装插件不会自动创建队列、科学环境或远端服务。

## 安装与分发

```sh
./install.sh plugin pack /absolute/plugin --output /absolute/plugin.tar.gz
./install.sh plugin install /absolute/plugin.tar.gz --install-root /absolute/coragent
./install.sh plugin list --install-root /absolute/coragent
./install.sh plugin disable chemical --install-root /absolute/coragent
./install.sh plugin enable chemical --install-root /absolute/coragent
./install.sh plugin remove chemical --install-root /absolute/coragent
./install.sh plugin gc --dry-run --install-root /absolute/coragent
```

纯 `SKILL.md` 目录也可安装，清单由安装器在临时副本中生成。官方源码位于 `packs/`；
Core 发行物不包含内置插件。在已安装的 Core 上，使用短名称（如 `chemical`）可通过
`--release-url`、`--release-version`、`--expected-sha256` 或环境变量
`CORAGENT_PLUGIN_RELEASE_URL` 从官方发布归档下载并按 `coragent-plugins-manifest.json`
校验 SHA-256，也可直接传入本地独立归档路径。
选择文件 `plugins/<name>.json` 指向不可变的 `plugins/.versions/<name>/<digest>/`。
升级影响新会话，已有会话及其重启的 Worker 保留首次绑定。停用或移除保留旧版本，供旧 Job、会话和资源恢复。
可通过显式命令 `install.sh plugin gc [--dry-run]` 回收无引用版本：GC 会保留所有被插件选择器、
持久化会话、托管资源以及工作区 Job `adapter_pin` 引用的版本（遇到损坏绑定时 fail-closed 拒绝删除）；
存在历史引用时不可手工删除 `.versions`。
`CORAGENT_PLUGIN_DIRS` 可显式指定开发来源，没有源码目录隐式回退。

## 统一契约

根 `plugin.json` 使用 Agent Plugins 1.0 schema，`name` 是插件 ID；
宿主声明仅放在 `extensions.org.coragent`，API 版本为 `api: 1`。旧 manifest 不兼容。
Python 负责唯一的清单、资源与依赖解析，Node 消费 `coragent-capabilities/1`。
完整 JSON 示例及字段见[英文契约](EXTENSIONS.md#manifest-and-namespaces)。

| 能力 | 声明与加载方式 |
| --- | --- |
| Skill | 默认 `skills/`，也可显式声明路径；按需读取 `SKILL.md` |
| 进程工具 | `tools` 声明 argv、输入 schema、effect、超时；进入现有工具权限边界 |
| Durable 扩展 | `durable` 声明模块工厂，返回 tools/hooks/sections/dispose |
| MCP | 标准 `mcp.json`；复用 Pi MCP 客户端，支持 stdio 与 streamable-http |
| 管理命令 | `commands`；通过 `plugin run` 显式执行 |
| 调度适配 | `adapters`；接入既有外部 Job 协议 |
| 托管资源 | `providers`；规划、创建、检查、核对和销毁 |
| 执行与环境 | `execution`、`environments`；使用既有计算目录及环境配方 |

`requires` 使用精确版本或 `*`，拒绝缺失依赖和循环依赖。损坏插件不阻断其他健康插件。
`resources.json` 对全部包文件记录 SHA-256（不含清单自身），拒绝符号链接、越界和篡改。
Skill 名称为 `<插件>/<Skill>`；工具名含命名空间和摘要，长度不超过 64。

## 手机端文件格式

插件可用 `extensions.org.coragent.material_extensions` 声明工作区文件后缀，最多 64 个且不可重复。
每项由英文句点和 1 至 16 个小写英文字母或数字组成。Host 仅允许当前发行版为该插件 ID 核准的后缀。
维护者审查 `packs/` 中的声明并用 `python3 tools/update_resources.py` 重新生成允许清单。
安装第三方插件不能扩大此范围。详见[文件访问契约](../contracts/files/README.md)。

请先升级 Core，再安装含此字段的插件。旧插件仍可加载，手机端访问其专用格式需要更新插件。
停用插件后，下一次文件请求即失去相应权限。

## 配置与调用

配置为 `[plugins.<插件>.<段>]`，通过插件验证器投影到私有
`generated/plugins/<插件>/<文件>`。凭据不会进入能力快照。
进程工具读写 `coragent-plugin-tool-request/1` / `coragent-plugin-tool-response/1`。
可信上下文包含工作区、会话、操作、Task、插件版本和资源/配置目录，模型参数不能替换。
`{python}` 使用 Host Python，`{plugin}/...` 解析包内资源。
`pass_environment` 显式转发变量；`config_environment: ["smtp.password_env"]`
转发私有配置字段指定的变量，支持邮件自定义密码变量。

工具 effect 为 `read` 或 `external_write`，沿用权限、任务、超时、取消和输出上限。
外部写入不自动重放，失联后先核对。MCP 工具默认按外部写入处理；`mcp_policy`
可显式声明读取。`mcp_config` 将 HTTP 服务绑定到已声明配置段的 `[headers]`。
连接和插件 dispose 在失败及 Worker 退出时释放。

Durable 模块收到插件身份、工作区/配置/数据目录及 `resource(relativePath)`；`host.pi` 提供 hook、section 和支持的 Pi Task 类型。
这是显式信任的进程内代码，资源校验不等于系统沙箱；安装含代码的插件即信任该代码。
支持 Pi Durable 接口，不直接加载 Pi Coding Agent ExtensionAPI，也不支持旧 SSE。

Durable 工具执行期间还可使用 `api.coragent.core` 调用现有研究、材料、Job 和 Task 公共命令，
并读取宿主绑定的工作区身份。读取工具不能借此写入，任务准入和完成验收保持由 Core 管理。
调用键、生命周期、错误和示例见 [Core 服务 API](PLUGIN_CORE_API.zh-CN.md)。

## 调度器与长期资源

```sh
./install.sh plugin run --install-root /absolute/coragent batch-schedulers verify_nodes -- --help
./install.sh resource plan pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource apply pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource inspect pool --install-root /absolute/coragent
./install.sh resource update pool --spec pool.json --install-root /absolute/coragent
./install.sh resource reconcile pool --install-root /absolute/coragent
./install.sh resource destroy pool --install-root /absolute/coragent
```

调度入口可配置 `adapter = "batch-schedulers.tri"`。本机 argv 从插件声明解析；
SSH 仍需指定提交主机上的 handler，安装控制器插件不会部署集群服务。
旧 Job 保存 adapter 与版本摘要，插件更新/停用/移除后通过原版本恢复；新提交要求该版本仍启用。

Provider 使用 `coragent-resource-request/1` / `coragent-resource-response/1`，
宿主先记录操作意图、资源所有者和版本摘要，再执行外部操作。创建失联保持 unknown，
禁止盲目重放或改绑 spec，先 reconcile。销毁使用固定版本，与当前插件是否启用无关。
卸载器先退役记录的资源，失败时保留归属与维护入口。详见 [Qrun](QRUN.zh-CN.md)。
科学环境继续使用独立的 `compute attach/prepare/verify`；没有旧 Qrun 专用安装分支。

维护资源清单使用 `python3 tools/update_resources.py`，检查使用 `--check`。
权限、执行预算与恢复边界由 Core 强制执行，不依赖模型是否遵循 Skill 内容。

## 会话绑定与恢复

首次创建会话时，在打开 Pi 数据库之前写入私有的 `extensions.json`，保存插件
ID、版本、摘要和不可变版本路径；`extension-capabilities.json` 保存实际工具名、
描述、参数 schema、effect/replay 元数据、扩展 section key 与插件 Skill 摘要。Worker 重启和其中的
Python 能力查询都使用原绑定，空插件会话也不会自动获得后来安装的插件。
备份时必须一起保留两个文件和 `session.sqlite`，插件版本目录需要留在原路径。

更新、禁用和移除插件作用于**新会话**。已有会话重启仍使用首次信任的版本；
禁用不等于撤销已有会话的权限，如需撤销，应另外停止/移除对应会话。
新 Job 提交仍检查适配器的确切版本当前是否启用；历史 Job 和资源继续按绑定恢复。

记录缺失或损坏、版本目录消失、代码摘要变化、工具或 section 接口变化，都会
明确阻止该会话恢复，其它会话仍可使用。没有旧数据库自动迁移：缺少绑定的旧库
只能恢复匹配备份或新建会话。首次启动不可用的插件也会固定为不可用，修复后应
新建会话。开发目录原地修改无法恢复旧代码，持久会话应使用安装后的不可变版本。
可使用 `install.sh plugin gc [--dry-run]` 显式回收无引用历史版本：该命令保留所有
启用/禁用选择器、会话 `extensions.json`、受管资源注册表及工作区作业 `adapter_pin`
引用的版本，并在任一会话绑定或资源注册表损坏时 fail-closed 拒绝清理。
`migration.py backup` 会同步备份插件版本库与会话绑定，`migration.py rebind` 支持
在迁移 `install_root` 时重写会话插件路径与能力摘要；运行中会话可通过 `session/query`
（`query="plugins"`）只读查询当前会话插件与脱敏诊断信息。

绑定不保存凭据和连接。启动时重新读取私有配置，只要实际注册接口不变即可轮换
凭据；工具描述和 schema 不应包含秘密。远端 MCP 只能检查暴露的接口，无法校验
远端实现代码和行为，需要部署侧单独固定服务版本。外部写调用断线或取消视为
结果未知，不自动重试；先向服务核对实际状态。

源码仓库中的 [`examples/plugins`](../examples/plugins/README.md) 提供可独立打包的
Skill、进程 Tool/MCP 与 Durable 工厂、调度器适配入口、资源 Provider 最小示例。
调度器示例未连接真实调度器，会明确拒绝提交，不伪造可用状态。


### MCP 可用性与大结果

能力绑定文件 v2 将 MCP 工具契约与实时连接状态分开保存。单个 MCP 服务离线不再
撤掉同包 Process/Durable 工具、hooks、sections 或 Skill，也不会因此级联禁用依赖插件。
恢复时按已记录 schema 注册工具；调用时才连接并核对完整接口。接口变化返回
`plugin_mcp_contract_changed`，不执行调用；离线返回 `service_unavailable`，明确标记
transient / not_executed。后续调用可重连，已发出的写调用不自动重放，诊断随连接更新。
首次绑定时没有发现工具的服务，需要新会话才能增加工具。

能力绑定文件仅接受 `coragent-session-capabilities/2`，旧 v1 文件按 fail-closed 明确拒绝，
不做隐式迁移。代码损坏、丢失或本地接口变化仍阻止恢复。凭据在连接时读取，不进入接口契约。
`optional_requires` 声明操作级可选依赖，不禁用整个插件；chemical 通过 email 声明的
`email_v1` 公共命令调用邮件服务。

三类插件工具和大型错误统一外溢至受管 Artifact。内联阈值、传输上限、分页与不可变
版本的校验复用策略见[运行时策略](RUNTIME_POLICIES.zh-CN.md)。
