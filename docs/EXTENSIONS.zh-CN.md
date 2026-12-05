# 可安装插件

[English](EXTENSIONS.md) | [简体中文](EXTENSIONS.zh-CN.md)

核心可在零插件状态启动，只负责会话、模型、任务权限、通用工具、Job 生命周期、研究记录和产物。
领域 Skill、外部工具、科学执行目录、验证器、调度适配器和环境配方由可选插件提供。
安装插件不会创建计算环境、队列或远端服务；计算实例通过 `compute attach` 独立绑定，
需要准备环境时显式运行 `compute prepare`。

## 生命周期

```sh
./install.sh plugin install chemical --install-root /absolute/coragent
./install.sh plugin install /absolute/my-skill --install-root /absolute/coragent
./install.sh plugin install /absolute/plugin.tar.gz --install-root /absolute/coragent
./install.sh plugin list --install-root /absolute/coragent
./install.sh plugin disable chemical --install-root /absolute/coragent
./install.sh plugin enable chemical --install-root /absolute/coragent
./install.sh plugin remove chemical --install-root /absolute/coragent
```

仅有 `SKILL.md` 的目录也能安装，frontmatter 的 `name` 作为插件 ID；安装器在临时副本中生成清单，
不修改源目录。官方源码在 `packs/`，安装后的选择文件为 `plugins/<id>.json`，
指向 `plugins/.versions/<id>/<digest>/`。升级、禁用和移除保留历史版本文件，供正在运行的
Worker 和已准备的 Job 使用；新 Worker 读取当前选择。不保留旧 manifest、CLI 或配置别名。

`chemical` 等短名称从源码检出目录解析。已安装的 Core 发布包不包含这些插件，
需要显式提供独立插件目录或归档文件。

未选择安装根目录时，可通过 `CORAGENT_PLUGIN_DIRS` 显式指定开发目录；不再隐式加载源码插件。
损坏插件会被诊断为不可用，核心及健康插件继续启动。

## 插件契约

清单使用 `plugin.json` / `coragent-plugin/1`，包含 `id`、`name`、`version`，可声明
`requires_core_api: 1`、`skills`、`execution`、`environments`、`config_sections` 和 `tools`。
完整 JSON 示例和进程协议见 [英文契约](EXTENSIONS.md#manifest-and-namespaces)。
`resources.json` 使用 `coragent-resources/1`，`files` 记录除清单自身以外所有资源（包含
`plugin.json`）的 SHA-256；拒绝符号链接、路径穿越、缺失或篡改资源。

插件 ID 以小写字母开头，只含小写字母、数字、连字符，最长 32 个字符。
Skill 名称为 `<插件ID>/<Skill名>`；工具为 `p_<插件ID中的连字符改为下划线>__<工具名>`；
执行目录 ID 必须以 `<插件ID>.` 开头；环境配方使用 `PLATFORM/ENTRY:<插件ID>.<配方名>`。

配置仅位于 `[plugins.<插件ID>.<配置段>]`，投影仅写入
`generated/plugins/<插件ID>/<文件名>`。各插件可以使用相同配置段或文件名，不能覆盖核心配置。
配置验证器在限时的独立 Python 进程内执行，仅依赖标准库。凭据引用 `credential:名称`
只在私有运行配置中解析。无效可选配置不阻断核心；启用该插件时严格校验。

## 外部工具

进程从 stdin 读取 `coragent-plugin-tool-request/1`，包含工具名、模型参数、插件版本身份和
Harness 提供的可信工作区、会话、操作、任务及配置目录上下文。stdout 返回
`coragent-plugin-tool-response/1`：`ok: true` 搭配 `result`，或 `ok: false` 搭配 `error`。
工具沿用核心权限与任务约束，设置执行超时和输出上限，取消时结束进程组；环境变量通过
`pass_environment` 显式透传。外部写入不会自动重放，失败后的不确定结果需先核对回执。
插件以服务账号执行，资源校验并非操作系统沙箱。

官方可选插件包括 `email`、`batch-schedulers`、`qrun`、`chemical`。
邮件使用 `[plugins.email.smtp]`，名称解析使用 `[plugins.chemical.name_resolver]`。
所有调度入口显式声明 `handler` argv，平台专有参数由适配器校验。

## 维护

```sh
python3 tools/update_resources.py
python3 tools/update_resources.py --check
python3 tools/lint_skills.py
```

核心 prompt 保留通用任务与证据原则，科学流程保留在按需读取的 Skill 中。
插件和 Skill 的完整性检查不代表模型一定遵循其内容；权限和执行预算仍由核心控制。
