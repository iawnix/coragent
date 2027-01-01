---
name: gaussian
description: 准备和执行 Gaussian 的 XYZ 或显式输入 Job，解析原生日志并保留 route、电子态、能量、梯度和频率证据。
---

# Gaussian 后端

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再读取本 Skill 中对应的输入与验证合同。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

Gaussian 用于优化、单点、QST/TS、频率、IRC、松弛扫描、电子态跟踪或最终日志证据时使用。本 Skill 负责 route、文件暂存、原生执行和解析；科学问题与验收标准由操作 Skill 决定。

准备 TS 输入时遵循[候选生成](../reaction-mechanism/references/candidate_generation.zh-CN.md)，提交前回读最终坐标。未改变的极小点不算独立初猜。`NoEigenTest` 跳过曲率检查，无法补出缺失的反应坐标。初猜被拒、Hessian 负特征值数不符、零虚频或模式偏离目标时，重试前查[恢复手册](../reaction-mechanism/references/recovery_playbook.zh-CN.md)。启动 IRC 前核对振动位移与预期成断键。

## 已注册适配器

`chemical.gaussian@1`：XYZ 快捷方式，支持 `sp/opt/opt-sp/opt-freq`、虚频自动消除闭环 `opt-freq-refine` 与单 Job `ts-irc-verify`（`Opt=(TS,CalcFC) Freq` → 双向 IRC → 双侧端点 `Opt Freq` → 统一能垒，支持可选 `--solvent` SMD 溶剂）；`chemical.gaussian-input@1`：完整 `.gjf/.com`，可做 QST、TS、频率、IRC、扫描和 Link1；`chemical.electronic-gaussian@1`：给定态的 `sp/opt`；`chemical.state-tracking@1`：电子态特征跟踪；`chemical.gaussian-evidence@1`：供 validation 使用的日志证据。路径梯度/NEB 位于 `reaction-mechanism`，鞍点/IRC 检查位于 `validation-energetics`。

上述计算应通过已注册适配器准备请求，再将该请求交给 `job_start`。`chemical.gaussian-input@1` 在准备阶段和 Gaussian 启动前分别检查显式输入；XYZ 快捷方式在运行时检查几何。软件/环境检查只确认 Gaussian 能运行，不代表新输入已通过检查。自定义多步流程中也应保留有检查的适配器调用，不要替换成未经检查的 `g16 < input.gjf` 脚本；文件准备、分析以及适配器范围以外的操作仍可使用通用 shell 工具。

## XYZ 快捷方式

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian --version 1 --input geometry=input.xyz --cpus 12 --job-memory-mb 16384 --output prepared/gaussian.json -- --task opt-sp --method M062X --basis '6-31G**' --charge 0 --multiplicity 1
```

`opt` 做几何优化，`sp` 做固定几何单点，`opt-sp` 两者都做。结果记录能量、收敛、优化几何、方法/基组、电子态、原生日志和解析摘要。

结合 `summary.optimization_completed` 与 `optimization_completion_reason` 读取优化状态。解析器识别 Gaussian 明确给出的可忽略力完成准则，同时保留原始四项收敛记录和更严格的 `final_convergence_satisfied` 标记。失败后从 `result.json.last_attempt` 和 `last_geometry.xyz` 检查最后结构、选择重启方案；随后按研究需要进行频率、模式和 IRC 检查。

## 显式输入

遇到 `%oldchk=ts.chk`，先核实检查点的来源和对应作业。假设检查点是 `art_12`，从工作区根目录运行准备命令，
在 `--` 分隔符前加入 `--input-artifact art_12 --dependency artifacts/art_12/payload=ts.chk`。
前一个参数记录证据来源，后一个参数将文件放到 Gaussian 实际读取的位置。请替换为真实 ID，逐一核对外部检查点和
`@include` 的路径。同一作业中较早的 Link1 段产生的检查点可在后续段直接复用。

文件暂存失败时，先检查已有 IRC 日志和路径数据再决定是否重算。使用笛卡尔坐标的 `CalcFC` 可以重新计算 Hessian。
独立核查起始几何、理论层级、电子态、方向、终止条件和端点身份，避免因后续检查点失败而丢弃已有证据。

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian-input --version 1 --input input=ts.gjf --collect results/ts.chk --output prepared/ts.json -- --method M062X --basis '6-31G**' --charge 0 --multiplicity 1 --validation none
```

可用 `--validation opt|sp|frequency|minimum|saddle|irc` 选择计算输出的检查类型；`--validation none` 只是不选择这些任务特定的输出检查，不会关闭输入验证。输入要有完整 Link1 元数据和末尾空白段。QST2/QST3 使用 [reaction-mechanism](../reaction-mechanism/SKILL.zh-CN.md) 的 `chemical.qst-prepare@1` 序列化映射结构，每套结构都有独立的标题、电子态和坐标块。将生成的输入交给 `chemical.gaussian-input@1` 准备，再用 `job_start` 提交准备好的请求，随后检查 `gaussian.out`、`parsed.json`、checkpoint、几何和验证字段。

准备阶段检查 section 结构、QST 块、声明的电子态与资源，以及显式笛卡尔几何。输入被拒绝后应修正并重新准备，不要改成直接 shell 提交来绕过检查。检查通过不代表 TS 猜测在化学上合理；应复用已优化片段，在放置时保持片段内部几何，编辑后检查反应中心角度和接触，见[反应几何](../reaction-mechanism/SKILL.zh-CN.md)。

route 与解析细节见 [L101 输入指南](references/l101_input_guide.zh-CN.md)、[电子态](references/electronic_states.zh-CN.md)、[松弛扫描](references/relaxed_scans.zh-CN.md)和 [Gaussian 验证](references/gaussian_validation.zh-CN.md)。

资源统一在 Job 准备阶段设置：`--cpus 12 --job-memory-mb 16384` 申请 12 核、16 GiB 总内存。省略的程序线程数跟随申请，Gaussian 的 `%mem` 会留出至少 256 MiB 且不少于总量 10% 的开销（此例为 14745 MiB）。显式 GJF 的 `%nprocshared`/`%mem` 会被读取但不改写；未指定作业资源时用于推导申请，已指定时检查线程冲突和内存余量。调整资源必须重新准备请求；默认值不是硬件上限。

## 查看和重新解析日志

探索性显式输入可选 `chemical.gaussian-raw@1`。它保留输入、依赖和资源检查，返回原生进程退出码，输出检查标为未评估。需要逐步验证的流程继续使用带检查的适配器。即使指定 `--validation none`，`chemical.gaussian-input@1` 仍会解析日志并检查终止状态、路线和能量。

下面两条命令分别准备请求，各自通过 `job_start` 提交。先收集第一项，再在已绑定 Task 的工作区中把 `art_12` 换成实际日志 ID 来准备第二项。已有日志时只用第二条。

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian-raw --version 1 --input input=sp.gjf --output prepared/raw.json -- --method M062X --basis '6-31G**'
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.gaussian-parse --version 1 --input log=art_12 --output prepared/analysis.json
```

`job_collect` 后查看 `output_dir` 下的 `results/gaussian.out` 或 `results/<step>/gaussian.out`，例如 `grep -nE 'SCF Done|Frequencies --|termination' -- "<output_dir>/results/gaussian.out"`。从 `job_logs` 可看包装脚本的输出。查看 `results/result.json` 里的 `program_returncode`、`parsing` 和 `check_status`，XYZ 步骤见 `last_attempt`。

`chemical.gaussian-parse@1` 使用 structure 后端，无需启动 Gaussian。默认解析最后一段，可在命令末尾添加 `-- --section-index 0` 选择首段。查看 `parsed.json` 中的终止状态和解析器冲突，得出科学结论前仍须领域验证。仅解析出错时先检查原日志并重试分析。

## 科学解释

快捷任务输出 `ts_diagnostics`，`scientific_validation` 保持 `not_assessed`。
单虚频不证明驻点；端点 RMSD 差异不证明反应连通性或目标材料身份；能量不同也不能
将同一几何判成不同产物。必须使用 `validation-energetics` 的驻点、模式和 IRC 证据
检查，并声明反应物/产物、电子态及原子映射。区分 E 与 G，解释势垒前核对温度与标准态。

`--endpoint-policy strict` 默认要求正反 IRC 完整。显式选择 `endpoint_relaxation`
才允许优化未完成路径的端点；`mode_displacement` 只使用正负模式种子，不执行 IRC。
IRC 失败不会自动替换方法，结果记录所选策略。

显式设置程序内存（`--memory-mb` 或 GJF `%mem`）与 Job 总内存可选择自己的开销预算，
只要求程序内存不超过总量；省略程序内存才采用默认预留。准备回执记录
`memory_policy` 和 `overhead_budget_mb`，预算不是实测 RSS 保证。
