# Skill 目录与加载语言

[English](README.md) | [简体中文](README.zh-CN.md)

**默认加载英文 `SKILL.md`。** Pi 先发现名称、描述和文件路径，Agent 按需读取正文与参考资料。
`SKILL.zh-CN.md` 是中文对照，不会根据对话语言自动切换，也不会作为重复 Skill 自动加载。
需要时 Agent 可以显式读取中文文件；回答和报告可以按用户要求使用中文。
实现与资源维护见[Skill 与科学执行目录](../docs/EXTENSIONS.zh-CN.md)。

Skill 提供科学操作、方法/后端适配和研究协调方面的指导，可以调用随附脚本，
也可以编写任务所需的输入和分析脚本。目录明确区分这些职责；脚本按分类目录提供唯一的执行器路径；`execution.json` 的便捷入口不构成能力上限。

`core/` 收纳内置的工作流、研究记录和执行平台 Skill。化学、邮件、批处理调度指引和 Qrun 位于 `packs/`（统一采用 `skills/` + `scripts/` 布局），作为可选插件显式安装后才可使用。插件自带 Skill、工具和资源，计算环境单独绑定或准备。Core 可在零插件状态运行。

### 科学工作流与证据（`packs/chemical`）

这些 Skill 描述科学阶段与证据门槛，并将具体电子结构计算委托给下面的后端适配器。

| Skill | 用途 |
| --- | --- |
| [structure-prep](../packs/chemical/skills/structure-prep/SKILL.zh-CN.md) | 准备与预检化学结构：解析名称/SMILES/材料输入、构建三维结构、执行几何安全预检与反应原子映射，以及定量评估结构指标。 |
| [reaction-mechanism](../packs/chemical/skills/reaction-mechanism/SKILL.zh-CN.md) | 开展化学反应机理研究：构建反应复合物、生成 TS 候选与反应路径（扫描、NEB、LLM 辅助 TS 构造）、搜索势能面交叉点（MECP）以及处理搜索受阻恢复。 |
| [validation-energetics](../packs/chemical/skills/validation-energetics/SKILL.zh-CN.md) | 选择计算化学后端与理论级别，验证极小点、过渡态与 IRC 连通性及作业状态，并汇总一致的热化学、能垒与反应动力学数据。 |
| [chemical-report](../packs/chemical/skills/chemical-report/SKILL.zh-CN.md) | 根据研究证据编写图文报告，包含分子结构、能量曲线、数据表、方法、结论和可追溯的来源。 |

### 方法与后端适配（`packs/chemical`）

这些 Skill 描述计算引擎或软件绑定，为上面的科学工作流提供配方、闭环算子和解析边界，
本身不定义研究问题。

| Skill | 用途 |
| --- | --- |
| [cf22d](../packs/chemical/skills/cf22d/SKILL.zh-CN.md) | 将已声明的 CF22D/PySCF 输入、闭环优化/TS 验证和解析证据适配到注册的 pyscf 绑定。 |
| [pyscf](../packs/chemical/skills/pyscf/SKILL.zh-CN.md) | 运行支持显式声明泛函的通用 PySCF DFT 工作流（`chemical.pyscf@1`），并提供独立脚本接口约定。 |
| [crest](../packs/chemical/skills/crest/SKILL.zh-CN.md) | 为有界构象和刚性片段集合操作适配 CREST，保留身份、证据与来源。 |
| [gaussian](../packs/chemical/skills/gaussian/SKILL.zh-CN.md) | 为已声明的量子化学计算适配 Gaussian，提供闭环优化/频率/TS/IRC 验证并说明解析边界。 |
| [xtb](../packs/chemical/skills/xtb/SKILL.zh-CN.md) | 将已声明的 GFN2-xTB 输入、闭环精修/TS/构象筛选、原生绑定和解析证据适配到注册后端。 |

### 协调与交付

| Skill | 用途 |
| --- | --- |
| [research-memory](core/research-memory/SKILL.zh-CN.md) | 用持久问题 Node、显式关系、执行观察与不可变 Result 恢复和推进研究。 |
| [research-workflow](core/research-workflow/SKILL.zh-CN.md) | 在 Pi 原生循环中协调研究问题、领域 Skill、持久 Job、材料和有依据的 Result。 |
| [email](../packs/email/skills/email/SKILL.zh-CN.md) | 提供通用 SMTP 邮件运输和持久、幂等的发送回执。 |

### 计算基础设施

| Skill | 用途 |
| --- | --- |
| [execution-platforms](core/execution-platforms/SKILL.zh-CN.md) | 命名平台、调度入口、环境、存储与多平台计划。 |
| [qrun](../packs/qrun/skills/qrun/SKILL.zh-CN.md) | 操作随附的本地 Qrun 作业队列，用于单机执行与资源限制管理。 |
| [batch-schedulers](../packs/batch-schedulers/skills/batch-schedulers/SKILL.zh-CN.md) | 配置 Qrun、TRI、PBS、Torque、Slurm 执行目标，查询资源并诊断作业状态、日志和恢复。 |
