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
```

纯 `SKILL.md` 目录也可安装，清单由安装器在临时副本中生成。官方源码位于 `packs/`，
短名称只方便在源码检出中选包。Core 发行物不包含官方插件，已安装 Core 应使用独立归档。
选择文件 `plugins/<name>.json` 指向不可变的 `plugins/.versions/<name>/<digest>/`。
升级影响新 Worker，活动 Worker 保留快照。停用或移除保留旧版本，供旧 Job、会话和资源恢复。
当前没有自动版本垃圾回收；存在历史引用时不可手工删除 `.versions`。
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

## 调度器与长期资源

```sh
./install.sh plugin run --install-root /absolute/coragent batch-schedulers verify_nodes -- --help
./install.sh resource plan pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource apply pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource inspect pool --install-root /absolute/coragent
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
