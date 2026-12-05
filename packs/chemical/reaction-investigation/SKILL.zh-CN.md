---
name: reaction-investigation
description: 从物种和机理假设开始，经过候选搜索、验证、能量学、恢复和证据结论，执行闭环反应研究。
---

# 反应研究

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再读取本 Skill 中对应的输入与验证合同。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

进行反应机理或过渡态研究时使用本 Skill。它协调领域 Skills，并保持一条化学决策闭环：定义假设、准备材料、构建候选、运行计算、验证证据、比较能量，再选择能区分假设的下一项实验。

## 工作流合同位置

工作流合同位于 [references/reaction_investigation.zh-CN.md](references/reaction_investigation.zh-CN.md)，英文版在同目录。它放在本 Skill 内，因为它描述反应研究的状态机和交接；通用 CoRAgent runtime 只保存 Node、Job、Artifact 和证据。

在所属问题已有的 plan、note 和 Result 中，保留相关基元步骤的物种身份、原子映射、电荷、多重度/电子态、环境、键变化、候选几何、验证状态、能量状态和下一项待调查内容。基元步骤、候选和验证阶段不自动要求另建 Node。检查计算输出后，有用观察或决策用 note，可复用结论用 Result；同一发现不必重复写。

## 闭环步骤

1. **定义**：写明反应物/产物，主动质疑给定步骤是协同还是需要分步中间体、显式溶剂/质子接力或不同自旋/质子化态，并列出能区分竞争机理的预测。
2. **准备**：用 `material-preparation` 解析名称/SMILES，在生成初始结构或优化物种之前，先从分子图建立原子身份和反应映射。保留给定坐标，后续计算持续沿用这套映射。
3. **评估**：用 `structure-assessment` 和 `geometry-preflight` 检查图、片段、电子态、接触和反应中心几何。
4. **构建**：用 `candidate-generation`（Code-as-Geometry / 内坐标合成、QST、扫描、直接 TS 或 NEB）与 `reactive-geometry` 构建接近姿态；保留 2–4 个正交假设，在 DFT 精修前做化学自审并用 `chemical.render@1` 目视检查复杂三维几何。
5. **运行与验证**：用 `method-selection` 选择后端，运行 Gaussian/xTB/CF22D，再用 `validation` 获取模式和 IRC 证据。
6. **比较**：用 `energetics` 计算相容的 E/ZPE/H/G、势垒、集合人口、TST、分支或动力学网络。
7. **恢复或结论**：失败时先用 `chemical.attempt-diagnostics@1` 检查轨迹/虚频诊断，写出物理归因与反事实修订后再调整构造、搜索或机理；成功时引用全部来源 Artifact、可复用的 TS 构造经验、竞争解释和不确定性，发布结果和下一项实验。
8. **交付**：用 `chemical-report` 生成表格、图、轨迹和可读证据包。

对显式多步路径可用 `chemical.pathway-check@1` 做独立审查，脚本为 [reaction-investigation/scripts/pathway_job.py](scripts/pathway_job.py)。反应研究闭环仍由本 Skill 协调。

## 决策习惯

在当前问题的证据中区分物种身份、基元步骤连通性、鞍点证据、能量学、动力学和稳健性；这种区分不要求每项检查都另建 Node 或 Result。失败搜索若揭示姿态、端点、电子态或机理错误，应保留并用于改变下一步。机理结论由这些记录的收敛证据共同支持。

多步或竞争解释研究可阅读[路径模型](references/pathway_model.zh-CN.md)、[分子准备](references/molecular_preparation.zh-CN.md)、[路径执行](references/pathway_execution.zh-CN.md)和[机理反思](references/mechanism_reflection.zh-CN.md)。

## Further references

- [strategy reflection.zh CN](references/strategy_reflection.zh-CN.md)
