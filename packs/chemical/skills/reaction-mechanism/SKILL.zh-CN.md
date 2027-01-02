---
name: reaction-mechanism
description: 开展化学反应机理研究：构建反应复合物、生成 TS 候选与反应路径（扫描、NEB、LLM 辅助 TS 构造）、搜索势能面交叉点（MECP）以及处理搜索受阻恢复。
---

# 反应机理研究

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再按当前机理阶段按需读取参考文档。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

使用本 Skill 规划并推进端到端反应机理研究：构建竞争路径模型、准备反应复合物与插值路径、生成 TS/中间体候选（受限扫描、ASE NEB、LLM 引导 TS 构造）、搜索自旋/电子态势能面交叉点（MECP），以及在搜索受阻或偏离目标时进行恢复。

搜索 TS 时先读[结构准备](../structure-prep/SKILL.zh-CN.md)和[候选生成](references/candidate_generation.zh-CN.md)。原子对应关系不确定时查[反应映射](../structure-prep/references/reaction_mapping.zh-CN.md)。使用 QST 或直接初猜前核对氢归属和反应中心。本地 Python 缺少科学计算包时，用已配置的 structure 环境构造几何。

两侧 XYZ 齐备时，在提出原子计数、端点守恒、原子映射或输入无效结论前，必须按[反应任务接口](references/reaction_task_interface.zh-CN.md)运行 `chemical.endpoint-balance@1`，并保留其报告作为证据。仅有反应物时可以探索候选，产物与守恒状态标为未确定，不得为通过检查编造产物坐标。

遇到 Link 101、插值碰撞、极小点或偏离目标的虚频时，查[恢复手册](references/recovery_playbook.zh-CN.md)和[搜索恢复](../validation-energetics/references/search_recovery.zh-CN.md)。保留诊断，构造几何上不同的候选或说明数值重试的依据。禁止为完成待办而用未改变的端点替代初猜。

插值失败或优化反复停滞时，提出下一个初猜前先读 [LLM TS 构造](references/llm_ts_construction.zh-CN.md)，结合轨迹复核原子映射和机理。停止前检查[恢复与停止条件](references/reaction_investigation.zh-CN.md)。

搜索恢复的路线决策属于 Agent 的科学判断，不由硬编码状态机代劳。先读取调度、环境、输入或求解器的原始诊断；仅在具备适用的成断键变化与几何/轨迹证据时运行 `chemical.attempt-diagnostics@1`（直接初猜同时做 `seed_audit`），纯执行、输入或无键变化的构象/扭转扫描故障应直接按对应诊断处理，切勿构造虚假的键变化。再依据证据在四类动作中选择：修复输入/执行故障、同路线数值或几何修订、按反应拓扑切换候选生成分支，或修订基元步骤假设；在所属 Node 中写明改变的变量与证伪预期。

## 参考文档路由

- **机理规划与反思恢复**：
  - [反应研究流程](references/reaction_investigation.zh-CN.md) — 机理研究的整体流程与关键决策门。
  - [路径模型](references/pathway_model.zh-CN.md) — 表示竞争路径、中间体与基元步骤。
  - [反应任务接口](references/reaction_task_interface.zh-CN.md) — 标准化反应研究任务与交接载荷。
  - [机理反思](references/mechanism_reflection.zh-CN.md) — 对照计算证据复核机理假设。
  - [策略反思](references/strategy_reflection.zh-CN.md) — 当能垒、选择性或收敛性偏离预期时调整搜索策略。
  - [恢复手册](references/recovery_playbook.zh-CN.md) — 诊断并恢复优化失败、错模式或路径停滞。
- **反应几何与路径准备**：
  - [反应几何](references/reactive_geometry.zh-CN.md) — 组装双分子/分子内反应复合物与受限接触。
  - [分子准备](references/molecular_preparation.zh-CN.md) — 准备对齐的端点结构以构建反应坐标。
  - [路径准备](references/path_preparation.zh-CN.md) — 准备带原子映射的 QST2 输入并检查端点对齐。
- **候选生成、扫描、NEB 与势能面交叉**：
  - [候选生成](references/candidate_generation.zh-CN.md) — 通过扫描、插值或启发式方法生成 TS 与中间体初猜。
  - [路径搜索](references/path_search.zh-CN.md) — 运行与检查最小能量路径搜索。
  - [路径执行](references/pathway_execution.zh-CN.md) — 执行多步路径生成工作流。
  - [ASE NEB 执行器](references/ase_neb_executor.zh-CN.md) — 结合 xTB 或 Gaussian 运行 `chemical.neb-*@2` 路径搜索。
  - [LLM TS 构造](references/llm_ts_construction.zh-CN.md) — 依据机理关键坐标构造定向 TS 初猜几何。
  - [交叉点执行](references/crossing_execution.zh-CN.md) — 搜索不同自旋或电子态间的最小能量交叉点（MECP）。
- **能力映射、调用卡与脚本布局**：
  - [能力映射](references/capability_map.zh-CN.md) — 将反应子任务映射到对应 executor 与后端。
  - [调用卡](references/call_cards.zh-CN.md) — 机理相关 executor 的简明 CLI 调用模板。
  - [操作入口](references/commands.zh-CN.md) — 已注册 executor、CLI 与产物合同。
  - [脚本布局](references/script_layout.zh-CN.md) — 机理、候选生成与交叉点辅助脚本说明。

## 下游交接

生成的 TS 初猜、中间体与交叉点应交由[验证与能量](../validation-energetics/SKILL.zh-CN.md)及具体计算后端（[xTB](../xtb/SKILL.zh-CN.md)、[Gaussian](../gaussian/SKILL.zh-CN.md)、[CF22D](../cf22d/SKILL.zh-CN.md)）完成闭环优化、频率/IRC 验证与能垒/动力学分析。
