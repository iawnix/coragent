---
name: pyscf
description: 运行通用 PySCF DFT 工作流（sp、opt、ts、freq、thermo、opt_freq_refine、ts_verify），支持显式声明泛函并提供独立脚本接口约定。
---

# PySCF 通用电子结构后端

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)。当目标平台配置了 `pyscf` 绑定且选定任意 PySCF/Libxc 泛函（如 `b3lyp`、`pbe0`、`m06-2x` 或 `CF22D`）时，使用 `chemical.pyscf@1`。若研究限定使用 CF22D，可使用 `cf22d` Skill 中的 `chemical.cf22d@1` 锁定 `xc=CF22D`。

当目标平台未配置 `pyscf` 绑定、通过直接 `job_start` 提交独立 PySCF Python 脚本时，按[独立 PySCF 脚本接口约定](references/standalone_api.zh-CN.md)组织脚本。

## 任务类型

`chemical.pyscf@1` 与 `cf22d` 共用同一套 PySCF/geomeTRIC 引擎，支持：
- `sp`、`opt`、`opt-sp`、`ts`、`freq`、`thermo`、`opt_freq`、`ts_freq`；
- 单 Job 闭环算子：`opt_freq_refine`（沿最低虚频位移再优化）与 `ts_verify`（`ts_freq` 加 `±` 简正模式端点 `opt_freq` 与统一 `ts_diagnostics`）。

`chemical.pyscf@1` 要求显式提供 `--xc`。可选参数包括 `--density-fit`（SCF、梯度与 Hessian 密度拟合加速）和 `--disp`（显式色散校正标签，如 `d3bj`、`d3zero`、`d4`，需要 `pyscf-dispersion`）。

## 典型请求

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.pyscf --version 1 --input geometry=input.xyz --output prepared/pyscf.json -- --task opt-sp --xc b3lyp --basis def2-tzvp --charge 0 --multiplicity 1 --threads 8 --memory-mb 8000
```

准备后用 `job_start` 启动、经 `task_update(action="wait")` 等待并由 `job_collect` 回收。输出结构（`results/result.json`、`results/geometry.xyz` 及每步 `pyscf.out`、`pyscf_result.json`、`pyscf_frequencies.json`、`pyscf_modes.json`、`pyscf_thermo.json`）遵循[共享 runner 合同](../validation-energetics/references/runner_results.zh-CN.md)。

## 科学解释

- 几何优化收敛本身不证明极小点或一阶鞍点，须在优化后的几何上计算解析频率。
- `ts_verify` 输出 `ts_diagnostics` 且 `scientific_validation` 保持 `not_assessed`；驻点、模式、连通性与原子映射核验由 `validation-energetics` 完成。
- 比较不同物种的能量或自由能前，须保持电荷、多重度（`2S+1`，内部换算为 PySCF `spin = 2S`）、泛函、基组、密度拟合、色散校正与网格级别一致。
