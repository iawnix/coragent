---
name: validation-energetics
description: 选择计算化学后端与理论级别，验证极小点、过渡态与 IRC 连通性及作业状态，并汇总一致的热化学、能垒与反应动力学数据。
---

# 验证、能量与方法选择

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再按当前验证、能量汇总或方法选择步骤按需读取参考文档。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

使用本 Skill 选择口径一致的理论级别与计算后端，审核驻点性质（极小点、过渡态、IRC/端点连通性、Gaussian/执行器输出），并汇总可比的能量、自由能剖面与反应动力学数据。

## 参考文档路由

- **方法与后端选择**：
  - [方法选择](references/method_selection.zh-CN.md) — 选择泛函、基组、溶剂模型以及粗筛/精修层级。
  - [操作后端映射](references/operation_backend_map.zh-CN.md) — 化学操作与受支持后端的映射说明。
  - [操作后端注册表](references/operation_backend_registry.zh-CN.md) — 机器校验的权威操作-后端注册表。
  - [能力矩阵](references/capabilities.zh-CN.md) — xTB、Gaussian、CF22D、CREST 及可选引擎的能力范围。
  - [后端合同](references/backend_contract.zh-CN.md) — 通用后端请求/结果合同与口径一致性要求。
  - [运行环境](references/runtime_environment.zh-CN.md) — 化学作业的环境与后端绑定规范。
  - [请求准备](references/request_preparation.zh-CN.md) — 准备标准化作业请求与输入。
  - [xTB 操作配方](references/xtb_operation_recipes.zh-CN.md) — 快速筛选与精修的推荐 xTB 配方。
  - [QBICS 后端](references/qbics_backend.zh-CN.md) — 宿主机配置了 QBICS 时的可选引擎说明。
- **结构、TS 与 IRC 验证**：
  - [通用检查](references/general_checks.zh-CN.md) — 基线收敛性、化学计量与电子态一致性核查。
  - [结构验证](references/structure_validation.zh-CN.md) — 核查优化极小点、无虚频状态与成键保持情况。
  - [过渡态验证](references/transition_state_validation.zh-CN.md) — 核查唯一虚频、振动模式特征与能垒一致性。
  - [连通性验证](references/connectivity_validation.zh-CN.md) — 对比优化前后及反应端点的分子连通图。
  - [TS 连通性](references/ts_connectivity.zh-CN.md) — 确认 TS 两侧端点连接到目标反应物与产物盆地。
  - [IRC 准备](references/irc_preparation.zh-CN.md) — 配置正反向 IRC 或正负虚频位移核验。
  - [IRC 验证](references/irc_validation.zh-CN.md) — 审核 IRC 端点能量、收敛性与结构归属。
  - [Gaussian 验证](references/gaussian_validation.zh-CN.md) — 审核 Gaussian 终止状态、SCF/网格/自旋污染与频率表。
  - [执行器结果](references/runner_results.zh-CN.md) — 检查标准化 executor 结果 JSON 与诊断信息。
  - [作业探针](references/job_probes.zh-CN.md) — 重试前探查运行中或失败的计算化学作业。
  - [搜索恢复](references/search_recovery.zh-CN.md) — 处理验证失败、残留虚频或 IRC 端点断连。
- **能量、热化学与动力学**：
  - [能量学](references/energetics.zh-CN.md) — 汇总一致的电子能、焓与吉布斯自由能剖面。
  - [能量执行](references/energy_execution.zh-CN.md) — 执行单点精修、溶剂化校正与剖面汇总。
  - [动力学执行](references/kinetics_execution.zh-CN.md) — 计算 TST 速率常数、分支比与温度依赖动力学。
  - [操作入口](references/commands.zh-CN.md) — 已注册 executor、CLI 与产物合同。

## 下游交接

驻点、IRC 连通性与自由能剖面全部通过验证后，使用[化学报告](../chemical-report/SKILL.zh-CN.md)生成结构化结论报告。
