# 维护者指南

[English](MAINTAINER_GUIDE.md) | 简体中文

CoRAgent 使用 Pi 原生 Harness。Host 负责工作区路由和认证，SessionWorker 负责持久输入和任务推进；Python Research Memory 保存原始要求、问题 Node、不可变 Result 与关系。`runtime-bridge` 只传输命令，CoRAgent Web 只读同一查询协议。当前职责边界见[架构](ARCHITECTURE.zh-CN.md)。

## 开发环境

安装固定 Pi 源码，通过 `python3 tools/test/runner.py prepare` 安装独立测试环境。
测试使用 `tools/test/environment.lock.txt`，默认位于 `<repo>/local_debug`，
可用 `CORAGENT_TEST_ENV_ROOT` 选择该私有目录下的子目录；本地运行拒绝目录外的路径。根目录的 `environment.lock.txt` 仅用于最小 Host，
不含科学依赖或 pytest。修改包布局前运行：

```bash
python3 tools/test/runner.py list
python3 tools/test/runner.py fast -- -q
npm run lint:public
```

完整 Python 套件使用 `python3 tools/test/runner.py source -- -q`。原生 lane 覆盖 Harness
Host、Pi 原生 client、会话历史隔离、Job Manager 投递、CoRAgent Link 以及固定 Pi 的
extension/provider 边界。统一运行器选择私有测试目录中准备好的固定依赖：

```bash
python3 tools/test/runner.py prepare
python3 tools/test/runner.py check --changed
python3 tools/test/runner.py native-pi
python3 tools/test/runner.py verify
```

运行器在 `local_debug/` 创建不可变源码快照、隔离工作区和进程清单；确定性测试禁止
外连，失败证据留在本机，结束时清理全部自有服务。不得上传其中的文件、日志或凭据。
`local_debug/` 下 `deps/`、`cache/`、`runs/` 等运行器托管区由 `tools/test/runner.py`
独占管理（通过 `gc --dry-run` / `gc --apply` 清理）；手工临时调试与验证目录统一建在
`local_debug/scratch/<YYYYMMDD>-<topic>/` 下并用后删除；长期保留环境放在
`local_debug/keep/`。`replay --run <id> --failed` 重放已记录的源码与依赖。

Native Pi Harness（当前固定 Pi 1.4）不需要 tmux，也是唯一支持的运行时，原 Pi 1.1
加载器与旧 `.jsonl` 会话兼容守卫已移除。不提供后端选择开关。不要用未固定或被修改的
Pi checkout 迁就测试。清单当前将 `remote-smoke`、`live-eval` 和 `live-recovery` 标为不可用：remote smoke 尚无可执行场景，live 场景使用已退役合同。仅补充配置不能启用；后续真实模型/远端验收需要当前合同的场景及明确的外部测试授权。

权威测试清单是 `tools/test/manifest.toml`，由 `tools/test/runner.py` 调度。
Python 测试按 `tests/unit/`、`tests/contract/` 和 `tests/integration/` 分组；Node
测试位于 `tests/node/`；共享 fixture 位于 `tests/support/`。外部探针和真实场景位于
`tools/test/probes/` 与 `tests/scenarios/`，不能加入默认 Python 测试套件。

## 研究记忆与执行边界

`workspace_manifest.json` 使用 `research_workspace/3`，Node 使用 `research-node/2`，Task 使用 `coragent-user-task/6`。运行时、合同和 Skill 必须同步部署，旧 Node/Task 格式没有兼容读取或字段别名。唯一命名空间是 `research_agent.research`，没有旧 state 或全局 progress 双协议。原始消息、Node 内容修订和运行事实来源分开；Node 目录保持稳定，多次尝试保留历史，不可变 Result 固定依据。

Agent 使用 research_read / research_search / research_create / research_update / research_result。创建只要求 goal，记事只要求 node_id 与 note，发布只要求 node_id 与 conclusion。创建前先恢复并复用相关问题；假设和科学方法属于 plan，过程决策属于 note，可复用结论属于 Result，不要求再抄成任务进展。Task 保留目标、条件、下一步、执行计划和控制，不保存第二份科学计划。身份、读取依据、修订号和事务由适配层提供。后台 Job 不修改 Node 内容版本。显式关系单次存储，反向查询自动生成；实际 uses 需要确证输入，搜索不是采用证据。

`as_assessment=true` 将 Result 发布与 Node 当前判断选定原子提交，读取过期时均不保存；普通发布与 supersedes 不自动选定最新结果。Brief 纳入范围内近期 note 和计数作为派生阅读视图，摘要不创建 Result 或选定综合判断。

Job Manager 拥有执行回执，Artifact Store 拥有文件和来源。Job Manager 的 next_run 投递 只依赖事件及投递身份，不读取 Memory sequence，也不要求 checkpoint。邮件去重属于发送回执，Memory 失败不能触发重发。新旧工作区不迁移或混写。

## 研究视图修复

先检查工作区，再按诊断重建可派生视图：

```bash
"$CORAGENT_PYTHON" apps/cli/workspace.py doctor --root /absolute/workspace
"$CORAGENT_PYTHON" apps/cli/workspace.py rebuild --root /absolute/workspace
"$CORAGENT_PYTHON" apps/cli/workspace.py doctor --root /absolute/workspace
```

重建以不可变记录和结果为依据，恢复 Node/map 索引、搜索索引与可读视图；不生成科学结果、不修改执行或邮件回执，也不迁移旧格式工作区。原始记录缺失或不一致需要修复真实来源，不能用重建伪造。研究更新通过公开工具进行；CLI 不接受旧 expected-version / observed-sequence 全局进度参数。

## 工具合同维护

科学命令构造器和解析器位于 `packs/chemical/<skill>/scripts/`，共享 helper
位于 `packs/chemical/_shared/`。`packs/chemical/` 是可选、自包含的插件（Plugin），
安装器支持 `--core-only` 与 `--pack` 选择；Core（`backend/src/research_agent/`、`skills/core/`、
`apps/`）保持领域无关，不得硬编码领域配置段、量子化学线程/GPU 假设或领域环境变量注入，
该隔离边界由 `tools/lint_architecture.py`（`npm run lint:architecture`）静态强制检查。

`backend/src/research_agent/jobs/` 负责通用本地和远端执行（日志读取统一经由
`backend/src/research_agent/jobs/log_reader.py`），`backend/src/research_agent/application/`
记录 Job 事实并将收集产物登记到 Artifact Store；公开命令字段由 `contracts/commands/` 定义，
生成的 Python 与 Node 目录在构建时核验。计算平台配置支持 `execution.d` drop-in 目录免重启热加载，
并提供独立的 `coragent compute`（`attach`/`detach`/`list`/`verify`）与 `qrun`
（`sub`/`wait`/GPU 探测/CPU 绑定）CLI；TriQueue v4（含 `tri node --json` 节点资源查询）与
Slurm/PBS 等调度器脚本集中在 `packs/batch-schedulers/batch-schedulers/` 维护。每个 Artifact 必须有
内容摘要和经过核实的位置。记录 scheduler、Job 身份、命令及收集结果时必须保留先前证据。

独立分析由 Skill 脚本通过通用 Job 执行。注册验证器和验收 profile 在 `packs/chemical/execution.json`
中声明，`backend/src/research_agent/application/validators.py` 验证并暂存声明的验证器和输入。
Python 独立核验执行目录；Pi 按 `package.json.pi.skills` 发现产品与领域 Skill。
修改资源后使用 `tools/update_resources.py` 更新摘要，再用 `--check` 检查。
默认发现英文 `SKILL.md`，中文入口为对照资料，须同步维护；详见 [Skill 与执行目录](EXTENSIONS.zh-CN.md)。
新增算法必须声明适用条件、反例、可重放候选，并在确定性输出语义变化时提升版本。
不要加入科学 successor routing。

Job 状态与恢复由 Job Manager 管理；派发意图、执行观察和收集证据必须遵守
工作区事务边界，同时保持查看、收集和取消能力。应测试 Harness client、Pi 资源与科学执行合同、Job Manager
重试与回执、wheel 安装、研究快照和检索的 Web 展示和源码篡改拒绝。当前证据以稳定的运维文档、
源码测试和组件测试为准，过时方案和一次性验收报告保留在 Git 历史中；尚未实施的提案单独标注和索引，不混入当前操作说明。

## 文档归属

- [ARCHITECTURE.zh-CN.md](ARCHITECTURE.zh-CN.md)：运行时和科学边界。
- [SOURCE_LAYOUT.zh-CN.md](SOURCE_LAYOUT.zh-CN.md)：源码目录、依赖方向与发行归属。
- [INSTALLATION.zh-CN.md](INSTALLATION.zh-CN.md)：安装、服务、升级和恢复。
- [TERMINAL.zh-CN.md](TERMINAL.zh-CN.md)：Pi 原生 TUI、Host、Phone 与 Monitor 使用。
- [EXECUTION_PLATFORMS.zh-CN.md](EXECUTION_PLATFORMS.zh-CN.md)、[QRUN.zh-CN.md](QRUN.zh-CN.md)、[TRI_OPERATIONS.zh-CN.md](TRI_OPERATIONS.zh-CN.md)：计算平台、`execution.d`、Qrun 与 TRI 运维。
- [EXTENSIONS.zh-CN.md](EXTENSIONS.zh-CN.md)：Skill 加载、提示词组装与 Plugin 执行声明。
- [PI_1_4_MIGRATION.zh-CN.md](PI_1_4_MIGRATION.zh-CN.md)、[PI_RUNTIME_PATCHES.md](PI_RUNTIME_PATCHES.md)：固定 Pi 1.4 运行时集成、补丁责任与回滚边界。
- `skills/core/` 与 `packs/chemical/`：面向用户的核心流程、科学方法与参考资料。
- `contracts/coragent-web/`：研究上下文、Node、Result 与记录响应的浏览器传输合同。

CoRHub 文档和移动发布工具由独立的 `corhub` 仓库维护。CoRAgent 拥有小型认证 Host
bridge 和可选 browser gateway；不得新增第二个 Pi 渲染器、Phone broker 或 alternate
session owner。

## 合同变更矩阵

| 变更 | 必须同步 |
|---|---|
| CoRAgent Host 协议或服务 | `apps/agent/`、启动器测试、CoRHub 客户端、架构文档 |
| Pi 源码版本或补丁 | `packaging/coragent_packaging/pi/`、`apps/agent/runtime/source.mjs`、`PI_RUNTIME_PATCHES.md`、`PI_1_4_MIGRATION.zh-CN.md`、`native-pi` 套件 |
| 工作区 schema | Research Memory 合同、bootstrap、验证测试、工作区参考 |
| 计算平台 / 调度器 / `execution.d` / Qrun | `packs/batch-schedulers/batch-schedulers/`、`backend/src/research_agent/jobs/`、`EXECUTION_PLATFORMS*.md`、`QRUN*.md`、`TRI_OPERATIONS*.md` |
| Plugin 与 Core 边界 | `packs/<name>/`、`tools/update_resources.py`、`tools/lint_architecture.py`、`EXTENSIONS*.md` |
| 科学软件 | Skill 脚本/解析器、环境配置、对应 Skill 参考、测试 |
| 科学分析 | 脚本、适用时的验证器/profile manifest、输入输出验证、科学反例、扩展资源摘要 |
| Job 执行与恢复 | 派发与回执事务、原生工具、重启和协调测试 |
| 包清单 | `package.json`、`packaging/coragent_packaging/manifests/package_inventory.py`、布局测试 |
| 安装或 service 路径 | `packaging/coragent_packaging/installer/`、卸载逻辑、安装文档 |

## 发布与回滚

仓库采用 `main` + `dev` 双分支开发与发布模型：

- `main`：稳定发布分支，只接收经过充分验证的 `dev` 合并或紧急 hotfix，每次正式发布在 `main` 上打 `vX.Y.Z` Tag。
- `dev`：日常开发与集成测试分支，默认新功能、重构和预发布（`vX.Y.Z-rc.N`）均在 `dev` 上推进。
- `.github/workflows/ci.yml` 对 `main`、`dev` 的推送以及所有 Pull Request 自动运行全部 8 组确定性测试套件。
- `.github/workflows/release.yml` 在推送 `v*` Tag 时自动触发，校验 Tag 与 `package.json` / `tools/version.py check` 版本一致、运行全部发布前静态与包边界检查、构建 suite 包并生成 `SHA256SUMS.txt`，最后发布不可变 GitHub Release（Tag 含 `-` 时自动标记为 Pre-release；同名 Release 已存在时拒绝覆盖）。

发布前本地验证与打标步骤：

1. 运行完整确定性测试与静态检查（`python3 tools/test/runner.py verify` 与 `npm run lint:architecture`）。
2. 使用 `python3 tools/version.py set <version>` 同步版本号（预发布如 `0.20.0-rc.1`，正式版如 `0.20.0`），并用 `npm run version:check` 核验。
3. 使用 `npm run release:agent`（可选）与 `npm run release:build` 构建 suite 包并检查 manifest。
4. 在新的私有目录（如 `local_debug/scratch/<YYYYMMDD>-release/`）安装并启动一个安装级 Host，验证通过后清理临时目录。
5. 提交版本变更并推送对应分支（预发布推 `dev`，正式版合并到 `main` 后推 `main`），再创建并推送匹配的注解 Tag（`git tag -a v<version> -m "Release v<version>" && git push origin v<version>`）触发自动发布。

package manifest、archive digest、Agent component 和 Pi source commit 必须一致。不要
发布 dirty source，也不要修改已 content-addressed 的 release。回滚只切换已验证的
release，不删除 workspace 科学记录。注意 Pi 1.4 会将会话 SQLite 数据库从 schema v1
升级到 v2（并在同目录保留升级前备份，如 `session.sqlite.pre-pi-1.4`）；回滚到 Pi 1.4
之前的版本必须同时恢复对应的升级前 SQLite 备份与工作区状态，详见
[Pi 1.4 迁移与回滚说明](PI_1_4_MIGRATION.zh-CN.md)。
