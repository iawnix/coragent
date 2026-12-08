---
name: structure-prep
description: 准备与预检化学结构：解析名称/SMILES/材料输入、构建三维结构、执行几何安全预检与反应原子映射，以及定量评估结构指标。
---

# 结构准备与预检

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再按当前阶段读取对应的参考文档。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

在运行几何优化、过渡态搜索或能量计算前使用本 Skill，涵盖紧密衔接的三个前置阶段：
1. **输入与材料准备**：解析化学名称与标识符，构建或导入分子/材料三维结构并保留来源信息。
2. **几何安全预检与原子映射**：在昂贵电子结构计算前筛查原子碰撞、价态/片段异常、电荷自旋一致性、局部诊断以及反应物-产物原子映射。
3. **结构评估**：计算键长、键角、二面角与 RMSD 等指标，定量比较候选几何结构。

## 参考文档路由

- **输入与名称解析**：
  - [名称解析](references/name_resolution.zh-CN.md) — 将化学名称、分子式或标识符解析为规范 SMILES/结构。
  - [结构输入](references/structure_input.zh-CN.md) — 构建、校验并规范化分子三维输入（XYZ、SMILES、构象、电荷/自旋）。
  - [材料输入](references/material_input.zh-CN.md) — 准备周期性、表面、团簇或材料输入并记录来源元数据。
- **几何预检、局部诊断与原子映射**：
  - [几何安全](references/geometry_safety.zh-CN.md) — 筛查原子碰撞、断片、异常接触与电子态一致性。
  - [局部诊断](references/local_diagnostics.zh-CN.md) — 优化前检查局部配位、键级与异常结构基元。
  - [反应映射](references/reaction_mapping.zh-CN.md) — 建立反应物-产物原子映射并核对化学计量与成断键变化。
- **结构比较与定量指标**：
  - [结构评估](references/structure_assessment.zh-CN.md) — 结构质量复核与候选结构分流。
  - [结构分析](references/structure_analysis.zh-CN.md) — 键长、键角、二面角、RMSD 与几何指纹计算。
- **操作入口与脚本布局**：
  - [操作入口](references/commands.zh-CN.md) — 已注册 executor、CLI 与产物合同。
  - [脚本布局](references/script_layout.zh-CN.md) — 准备与预检脚本目录说明。

## 下游交接

结构通过预检与映射核对后，转交[反应机理](../reaction-mechanism/SKILL.zh-CN.md)开展路径/TS 生成，或转交[验证与能量](../validation-energetics/SKILL.zh-CN.md)及具体计算后端（[xTB](../xtb/SKILL.zh-CN.md)、[Gaussian](../gaussian/SKILL.zh-CN.md)、[CF22D](../cf22d/SKILL.zh-CN.md)、[CREST](../crest/SKILL.zh-CN.md)）。
