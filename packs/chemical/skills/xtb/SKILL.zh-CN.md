---
name: xtb
description: 运行 GFN2-xTB 单点、优化、Hessian、虚频自动消除精修与 TS 正负模式端点诊断，并为扫描、梯度和路径搜索提供 xTB 计算器。
---

# xTB 后端

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再读取本 Skill 中对应的输入与验证合同。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

xTB 适合快速构象精修、固定几何能量筛选、频率与热化学、虚频消除、TS 端点诊断、受限扫描、梯度计算和早期反应路径探索。明确电荷、多重度、溶剂和优化级别，使各阶段结果可比较。

## 注册包装器

`chemical.xtb@1` 支持从 XYZ（或 `art_<N>` Artifact ID）运行 GFN2-xTB，`--task` 支持：
- `sp` / `opt` / `opt-sp`：单点或几何优化；
- `hess` / `ohess`：Hessian 频率 + `--temperature` 指定温度的热化学（默认 298.15 K）（ZPE、H、G、虚频数），`ohess` 同步完成优化与频率；
- `ohess-refine`：单 Job 闭环极小点精修，检测到虚频时自动沿最低虚频本征矢微扰（`--disp-step`，默认 `0.15` Å）并重跑 `--ohess`（最多 `--max-refine` 轮，默认 `2`）；
- `ts-verify`：单 Job 过渡态诊断，运行 `--hess` 核查是否仅 1 个虚频，自动沿该模式正负微扰并并行执行两端 `--ohess`，返回势垒（`ΔE‡`、`ΔG‡`）与端点区分判定；
- `ts-opt-verify`：单 Job TS 优化尝试与闭环诊断，通过 P-RFO/Bofill（`--max-ts-steps`、`--hess-recalc`、`--grad-tol`）优化候选态，再运行 `ts-verify` 双侧端点诊断；
- `conformer-screen`：单 Job 多帧 XYZ 构象去重（`--rmsd-threshold`）、并行 `ohess-refine` 与指定温度（`--temperature`，默认 `298.15` K）Boltzmann 加权系综自由能汇总。

主要参数：`--charge`、`--multiplicity`、`--opt-level normal|tight|verytight`、`--solvent <alpb溶剂>`、`--max-refine`、`--disp-step`、`--max-ts-steps`、`--grad-tol`、`--rmsd-threshold`、`--max-conformers`、`--temperature`。

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.xtb --version 1 --input geometry=art_1 --output prepared/xtb.json -- --task ohess-refine --charge 0 --multiplicity 1 --opt-level tight
```

结果包含优化几何、能量/热化学/频率摘要、精修或 TS 诊断报告、原生输出、电子态/溶剂字段和来源 digest。准备请求并用 `job_start` 标准 Job 生命周期执行，检查解析摘要后再交给下一步。

## 反应路径操作

`chemical.scan-xtb@1` 是 `reaction-mechanism` 和 `reaction-mechanism` 使用的受限扫描/预优化计算器；`chemical.gradient-xtb@1` 提供梯度；`chemical.neb-xtb@2` 通过 ASE NEB v2 使用 path_xTB。需要调用 xTB 的自定义 Python 脚本也可直接通过 `executors --script my_script.py --backend path_xtb` 准备（激活后的原生可执行路径通过 `CORAGENT_BACKEND_COMMAND` 传入）。xTB 适合宽搜索，重要候选再用 CF22D 或 Gaussian 精修。

字段和原生输出解析见 [xTB 执行器](references/xtb_executor.zh-CN.md)与[后端合同](references/xtb_backend_contract.zh-CN.md)。其它原生功能可通过 generic Job 配置控制文件和收集输出。

## 科学解释

快捷任务输出 `ts_diagnostics`，`scientific_validation` 保持 `not_assessed`。
单虚频不证明驻点；端点 RMSD 差异不证明反应连通性或目标材料身份；能量不同也不能
将同一几何判成不同产物。必须使用 `validation-energetics` 的驻点、模式和 IRC 证据
检查，并声明反应物/产物、电子态及原子映射。区分 E 与 G，解释势垒前核对温度与标准态。

`--max-conformers` 是可选评估预算，省略时评估全部去重输入。结果记录已评估数、
延后索引和终止原因；完成输入集合不代表穷尽化学采样。迭代/精修次数是可调整的
算法预算，耗尽预算不等于收敛。
