# 安装与配置

CoRAgent 采用一份主配置 `config.toml` 和相邻的 `credentials.json`。
新布局不兼容安装根下的旧 `etc/`、`var/`；不会自动搬迁或删除旧部署。

## 目录与归属

| 内容 | 默认位置 |
| --- | --- |
| 程序版本、Pi 和 Host 运行环境 | `~/soft/coragent/` |
| 独立卸载与维护代码 | `~/soft/coragent/libexec/maintenance/` |
| 主配置与凭据 | `~/soft/coragent/config/` |
| 安装记录、Host 状态、会话、日志、缓存 | `~/soft/coragent/state/` |
| 研究工作区与 Job 文件 | `~/DATA/coragent/workspaces/` |

通过 `paths.software_root`、`paths.state_root`、`paths.workspace_root` 配置三个根目录；
配置目录由 `--config` 指定的文件位置确定。配置和状态可分别使用软件根下专用的 `config/`、`state/`，研究工作区必须独立。
共享数据路径中的配置级别别名会统一解析；工作区内部的路径安全检查仍然保留。
安装记录会绑定软件根、配置文件和状态根，修改这些位置需要显式重新部署。

默认软件目录包含程序、运行环境、`config/`、`state/`、`generated/`、`jobs/`、`backups/`，以及不含凭据的安装定位记录 `installation.json`。
若 `paths.state_root` 指向软件根之外，`generated/`、`jobs/`、`backups/` 位于该状态根下；
配置目录由所选 `--config` 路径决定。
本机状态目录包含 `installation/`、`host/`、`pi/sessions/`、`logs/`、`cache/`。
`generated/` 及 `pi/agent/models.json` 是组件需要的生成文件，不能作为第二份配置修改。
配置只沿一个方向流动：校验待安装设置，保存 `config.toml` 和 `credentials.json`，再生成组件输入。
安装器不会从生成文件反向推断用户设置。

各子目录职责、维护工具的旧路径迁移和运行环境位置见[安装布局](APP_LAYOUT.zh-CN.md)。

## 准备配置

从 `config/config.example.toml` 和 `config/credentials.example.json` 开始，按实际用户修改绝对路径。
配置目录权限应为 0700，凭据文件必须为 0600。

主配置分为：

- `paths`：程序、本机状态、共享工作区位置。
- `service`、`web`：服务范围及 Web 监听设置。
- `models`：Pi 模型提供方定义。
- `execution`：默认执行目标、调度接入和计算环境绑定。
- `plugins.email.smtp`：通知邮箱设置。
- `plugins.chemical.name_resolver`、`remote_host`：可选的名称解析和 SSH 终端设置。

`execution` 使用 `config/job.execution.example.toml` 的目标格式，直接合并其 `[execution]` 表。
不要再套一层 `[execution.execution]`。

计算执行、邮件和在线名称解析均可不配置。此时仍可创建工作区、维护研究记录和运行研究任务，
安装器不会创建 Qrun 队列，也不会启用 PubChem/OPSIN。任务首次需要计算时再绑定平台与调度入口，
普通 shell 命令仍在本机执行。已有结构输入与本地分子图检查不要求在线名称解析服务。

启动时检查核心配置，并在 `generated/configuration-status.json` 中记录可选组件的配置错误。
使用对应操作时会明确报告该组件不可用，不会自动换用另一个服务。普通启动不探测 SMTP、SSH
或 HTTP 服务；安装时在激活前校验已配置组件，具体操作再检查所需的外部资源。

凭据文件的 `models` 对象保存 Pi 原生提供方认证，包括 OAuth 刷新结果。
`secrets` 对象保存命名字符串。主配置使用 `credential:名称` 引用，例如：

```toml
[plugins.email.smtp]
enabled = true
provider = "smtp"
preset = "custom"
host = "smtp.example.com"
port = 465
security = "ssl"
username = "research@example.com"
recipient = "research@example.com"
password = "credential:smtp_password"
```

也可引用外部 `password_file` 或 `password_env`。外部凭据不会因为卸载而被删除。
模型认证直接在同一份凭据文件内加锁更新，启动时不复制旧认证覆盖刷新结果。
模型的 `thinkingLevelMap` 中用 `false` 表示不支持的思考档位；生成 Pi 配置时会转换为其原生 `null`。

邮件插件的工具仅透传 `CORAGENT_SMTP_PASSWORD`：使用 `password_env` 时设置为该名字，
并在 `service.pass_environment` 中显式列出它；通过服务管理器注入，安装器不捕获变量值。
也可使用 `credential:名称` 或私有绝对路径 `password_file`。

## 安装、检查与更新

```sh
./install.sh --config /absolute/path/config.toml --dry-run
./install.sh --source local --config /absolute/path/config.toml
```

默认来源为 GitHub；`--source local` 使用本地检出，`--source package` 使用完整发布包。
无交互安装增加 `--non-interactive --yes`。`--dry-run` 不下载、安装或启动服务，且不输出凭据。

安装器准备 CoRAgent 自身的 Python/Pi 运行环境、生成服务并检查已配置的执行环境。
默认**仅安装核心**（`skills/core/`，不安装插件）。如需启用化学等可选插件（Plugin），
可在安装时传入 `--plugin chemical`（或本地插件目录 / `.tar.gz` 归档），安装到
`<install_root>/plugins/`；也可在安装后单独管理：

```sh
./install.sh plugin install chemical --install-root /absolute/coragent
./install.sh plugin list --install-root /absolute/coragent
./install.sh plugin remove chemical --install-root /absolute/coragent
```

CoRAgent 核心、插件（Plugin）、Qrun 队列与计算节点软件环境彼此解耦、可独立运维。
升级或安装核心时传入 `--core-only` 可跳过计算环境准备；外部资源始终通过独立子命令管理：

```sh
./install.sh plugin install /absolute/qrun.tar.gz --install-root /absolute/coragent
./install.sh resource apply pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource list --install-root /absolute/coragent
./install.sh compute attach ./com30.toml --install-root /absolute/coragent --verify
./install.sh compute list --install-root /absolute/coragent
./install.sh compute detach com30 --install-root /absolute/coragent
./install.sh compute prepare --install-root /absolute/coragent --plugin chemical --job-profile local/main:chemical.structure
./install.sh compute verify --install-root /absolute/coragent
./install.sh plugin run --install-root /absolute/coragent batch-schedulers verify_nodes -- --config /absolute/path/config.toml --platform cluster --nodes '["node1"]' --directory /absolute/verify-dir
```

计算环境**无需在安装 CoRAgent 核心时提前配好**。可先使用 `--core-only` 安装并启动核心，
后续随时通过 `install.sh compute attach|detach|list` 以插件方式向 `<config_dir>/execution.d/`
挂载、替换（`--replace`）或卸载独立的计算平台 TOML。校验通过后会自动合并并原子更新
`generated/job.toml`，运行中的 CoRAgent 在下一次准备或提交作业时立即热加载生效，**无需重启核心服务**。

科学计算环境独立准备后在 `execution.platforms.<platform>.bindings` 或入口覆盖中绑定。
主安装器不创建科学环境；平台与 Qrun 参数采用 `PLATFORM/ENTRY`，见
[计算平台](EXECUTION_PLATFORMS.zh-CN.md)。环境准备详见
[科学执行与运维](SCIENTIFIC_CAPABILITIES_OPERATIONS.zh-CN.md)。

安装器不会隐式导入 `~/.pi/agent`。模型和执行设置可通过 `--agent-config-dir`、
`--job-config` 显式导入。插件配置直接写入 `[plugins.<插件ID>.<配置段>]`。
旧 `--pack`、邮件参数、`--name-resolver-config` 和顶层通知/名称解析配置不受支持。

在线化学名称查询使用 `[plugins.chemical.name_resolver]`。本机投影位于
`generated/plugins/chemical/name-resolver.toml`；远端绑定必须使用计算节点可读的路径。
插件安装不会自动部署计算环境或启用远端服务。

模型和通知设置修改后重启 Host 生效；服务范围、Web 地址等服务设置修改后，重新运行安装器应用。
模型请求和任务自动续接前会检查 Python 后端连接。每个会话进程最多尝试替换关闭的连接两次，
通过只读工作区检查验证新进程，不重放失败的请求。恢复失败时，独立的 Pi 任务存储会记录
`runtime_transport` 和 `attention_required`；普通模型回复不会清除此状态。
对于结果不确定的操作，应先核对原作业和事务回执，修复运行时后再显式恢复任务。
会话进程的重建次数耗尽后，需要替换该进程（例如重启 Host）才能重新获得恢复预算。
计算子进程使用隔离的标准输入，不继承后端接收指令的 JSONL 通道。
同一安装的更新复用主配置，通过本地维护记录保护服务停止、版本切换与失败恢复。
激活前失败恢复原配置和版本；激活后失败保留新状态，重新运行安装器修复。
新版安装器会将维护工具更新到 `libexec/maintenance/`，完整写入并更新卸载入口后清理旧的
`runtimes/maintenance/`。仅更新维护工具不代表 `current` 指向的主程序版本已升级。

```sh
python3 /absolute/coragent/current/agent/packaging/coragent_packaging/installer/app_layout_doctor.py \
  --config /absolute/path/config.toml --json
```

将 `/absolute/coragent` 替换为软件根。从源码检出运行时，使用相对于检出根的
`packaging/coragent_packaging/installer/app_layout_doctor.py`。

## 升级后预览清理计划

在源码检出目录中先预览清理计划。

```sh
PYTHONPATH=backend/src python3 -m research_agent.bootstrap.migration --install-root /absolute/coragent gc --keep-releases 2 --dry-run
./install.sh plugin gc --install-root /absolute/coragent --dry-run
```

第一条命令把当前版本计入保留数量，其余名额按发布目录的修改时间从新到旧选取。每个保留版本都会保护相应的 Pi 运行时和 Python 环境，多个版本可以共享同一个环境。查看 `release_kernels` 核对对应关系。若 `kernel_gc_skipped` 非空，所有 Python 环境都会保留，字段中会说明原因，例如保留版本缺少可验证的元数据。发布目录和 Pi 运行时仍可能被清理。

插件版本有独立的[引用检查](EXTENSIONS.zh-CN.md)。请分别核对两份计划。去掉某条命令的 `--dry-run` 只会执行该条命令的清理。

## TRI 与共享计算环境

TRI 是独立集群基础设施。CoRAgent 的配置只描述如何连接与提交任务，不管理 TRI server/client、
节点注册、认证配置或集群数据库。TRI 服务与集群计算软件不随 CoRAgent 卸载。

多节点共享软件时，在有写权限的节点安装一次，各计算节点分别验证运行兼容性。
共享软件的缓存、临时文件应写到各节点本地。TRI 在线不代表所有计算后端都已准备好。
资源申请与具体节点选择使用现有外部 Job 接口，见 [EXTERNAL_JOBS.zh-CN.md](EXTERNAL_JOBS.zh-CN.md)。

研究 Job 的归档目录仍位于工作区 `runs/jobs/<job-id>/`。
外部目标可设置 `file_mode="shared"` 直接在该目录执行；默认仍为暂存传输。
共享检查和配置方式见 [外部任务](EXTERNAL_JOBS.zh-CN.md)。

Qrun 资源池通过插件 Provider 显式管理，主安装器不创建或改写队列。
资源 spec、创建返回的 handler、失联核对和退役流程见 [Qrun 运维](QRUN.zh-CN.md)。

## 卸载

```sh
./uninstall.sh --config /absolute/path/config.toml
```

默认移除应用程序及匹配的服务，保留配置、会话和研究工作区。
`--purge-config` 清理主配置、凭据和生成配置；`--purge-workspaces` 显式清理工作区、会话与本机托管 Job 文件；
`--purge-runtime` 只清理有匹配归属记录的 CoRAgent 自身运行环境。
卸载会移除所属本机与 SSH Qrun 队列服务，默认保留队列历史与计算目录。
未完成作业会阻止卸载，除非传入 `--cancel-resource-jobs`；`--purge-resource-state`
可删除队列历史。`--purge-all` 包含历史清理，但不隐含取消作业。
它不会清理独立计算环境、独立管理的 Qrun 或 TRI。卸载只删除选定配置文件，不递归删除其父目录中的其他文件。
安装根下的 `uninstall.sh` 使用 `libexec/maintenance/` 中的独立代码，因此删除源码检出后仍可卸载。
未指定 `--install-root`、`--config` 或 `CORAGENT_CONFIG` 时，维护工具会从自身位置推断安装根；
显式参数和配置仍优先。默认卸载保留维护工具，`--purge-config` 同时删除维护目录与该卸载入口，
并清理旧的 `runtimes/maintenance/`。

备份默认保留，只有 `--purge-backups` 或 `--purge-all` 才会删除。安装根内存在备份或受管队列时，`--remove-root` 还要求对应的备份、队列清理选项。普通卸载保留目录内的配置、任务数据和队列历史。

## 测试

所有本机测试安装、环境、缓存、临时文件和证据必须位于项目的 `local_debug/`，使用本地确定性
模型与假凭据。测试结束后停止并删除测试服务。该目录不得进入 Git、发布包、外部缓存或附件。
