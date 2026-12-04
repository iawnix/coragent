# Skill 与科学执行目录

[English](EXTENSIONS.md) | [简体中文](EXTENSIONS.zh-CN.md)

项目将方法指导、便捷执行入口和实际计算环境分别维护。Agent 可以根据研究问题编写输入与脚本，
通过通用 Job 执行；内置入口不构成能力白名单，也不规定研究步骤。

## Skill 发现与语言

根 `package.json` 的 `pi.skills` 仅声明核心技能 `skills/core/`。可选的领域包（Domain Pack，例如 `packs/chemical/`，自带 `coragent-domain-pack/1` 规范的 `pack.json` 与独立 `resources.json`）通过 `--pack <id-or-path>` 或 `./install.sh pack install <id-or-path>` 安装到 `<install_root>/packs/<id>/`（或通过 `CORAGENT_PACK_DIRS` 指定）。
`apps/agent/resources/skills.mjs` 校验核心发布资源与全部已安装领域包后调用 Pi 的 `loadSkills`，并关闭默认目录发现。
Pi 从 Skill 目录的 `SKILL.md` 发现技能；当前这些入口使用英文。
名称、描述和文件位置用于技能选择，正文由 Agent 按需读取，参考资料继续按需展开。

`SKILL.zh-CN.md` 是供阅读和维护的中文对照，不会因用户使用中文或系统 locale 为中文就替换英文入口，
也不会作为第二个独立 Skill 自动加载。Agent 可以在需要时显式读取中文文件；回复和报告语言遵循用户要求。
中英文须同步维护；仅修复中文不能修复默认加载的英文指导。完整入口见 [Skill 目录](../skills/README.zh-CN.md)。


## 资源分组

`skills/core/` 负责不依赖领域的任务工作流、记录、调度和交付；可选领域包（如 `packs/chemical/`）负责化学方法、软件适配、科学验证与化学报告。两者使用同一 Skill 加载器；分组不改变指令优先级或执行权限。CoRAgent 核心可在不安装任何领域包的情况下独立安装和运行。

每个领域包独立维护自身的 `pack.json`、`resources.json`、`execution.json`、`environments/manifest.json` 和 `_shared/` 脚本依赖。这些是自包含的执行与环境资源，不是额外的 Skill。执行资源路径相对于执行目录文件所在目录，环境锁文件和检查路径相对于环境清单。实际 target 绑定决定 Job 在哪里执行以及使用什么软件；领域 Skill 不选择 TRI、Slurm 或直接执行。

带脚本的 Skill 链接自身的操作入口与合同。[脚本索引](skill-script-routing.zh-CN.md)只提供导航，不重复维护这些合同。

## 系统提示词

`apps/agent/runtime/setup.mjs` 将工作目录、`apps/agent/prompts/coragent.md` 和已发现的 Skill 描述组装为系统提示词。
`apps/agent/prompts/coragent.zh-CN.md` 是中文维护对照，不会同时注入，也不会随会话语言自动切换。
`/sys-prompt` 可以检查当前 worker 的实际提示词及来源。

系统提示词保留跨任务通用的决策规则：指令优先级、研究对象、执行归属、授权与预算、证据标准、
结果纠正和沟通。具体科学方法与完整工具示例留在按需读取的 Skill 中。
工作区 AGENTS.md 由提示词要求 Agent 主动读取，不在上述组装步骤中自动拼接。
Research Context 在每次 generation 准备时读取有限概览，仅在范围或相关事实变化时追加上下文。
`beforeRequest` 提供当前任务控制信息并检查输入预算；历史概览不赋予新指令或授权。
详见[研究上下文](RESEARCH_CONTEXT.zh-CN.md)。

资源摘要检查能验证加载字节，确定性测试能验证注入与记录行为；这些检查不能证明模型会遵循所有准则，
也不能替代实际费用限制或执行权限控制。

## 说明的归属

| 层 | 内容 |
| --- | --- |
| 常驻提示 | Task、Node、Job、Artifact、Result 的基础语义和跨任务原则 |
| 工具描述与 schema | 单次操作、参数、直接副作用和关键前置条件 |
| research-memory | 问题组织、观察、证据引用、结论发布与修订 |
| research-workflow | 委托范围、执行协调、等待、用户控制、恢复与验收 |
| 调度器和领域 Skill | 平台接入与诊断、科学方法、软件使用与科学检查 |

工具由运行时独立注册，不依赖 Skill 正文是否读取。模型工具与后端命令使用同一 snake_case 名称，例如 `research_read` 和 `job_start`；内部专用命令不会自动暴露给模型。`/research read` 等终端命令是独立的用户入口。工具索引见[模型工具](../contracts/commands/public-tools.zh-CN.md)。

命令目录使用 `coragent-command-catalog/2`，调用方与生成目录需同步更新；旧点号命令直接拒绝，不提供别名。既有事务 operation 标签和请求 ID 属于不可变存储身份，不参与命令分派；保留它们以维持回执摘要和幂等恢复。

## execution.json 的作用

已安装领域包在各自的 `pack.json` 中声明执行目录（例如 `packs/chemical/execution.json`）。
Python 的 `backend/src/research_agent/application/execution_catalog.py` 独立发现、校验并加载它们。
该文件声明：

- `executors`：便捷执行入口的 ID/版本、脚本、参数模板、输入角色、输出文件、依赖和资源摘要。
- `validators`：针对具体证据的检查脚本及输入契约。
- `acceptance_profiles`：特定交付物的检查清单；适用范围由具体 profile 决定。

它不加载 Skill，不编排 workflow，也不把 Agent 限制在这些脚本内。
选择 `--executor` 或 `validator_id` 时必须使用已登记 ID 和版本；这是所选便捷入口的契约。
对目录外的方法，可以直接通过 `job_start` 提交明确的 command、inputs、outputs 和 platform，
或使用准备器的 `--script <file.py> --backend <binding>`。无需为每个新任务修改此 JSON。
实际程序、Python、激活脚本和计算资源由 `config.toml` 的
`execution.platforms.<platform>.schedulers.<entry>.bindings` 配置，运行时通过 `CORAGENT_JOB_CONFIG` 读取生成的组件配置。

完整的准备、提交、收集与恢复过程见[科学计算指南](SCIENTIFIC_CAPABILITIES_OPERATIONS.zh-CN.md)。

## 维护

`packaging/coragent_packaging/manifests/resources.json` 保存随包 Skill、参考资料、脚本和提示词的资源摘要；执行目录另行固定其脚本依赖。
修改资源后运行：

```bash
python3 tools/update_resources.py
python3 tools/update_resources.py --check
python3 tools/lint_skills.py
```

新增 Skill 放入已声明根目录，并提供中英文入口及对应参考资料。
仅在新增可复用的便捷执行入口时更新执行目录。核心工具装配属于 `apps/agent/`。
