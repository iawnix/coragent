# 候选生成

候选生成用于创建后续过渡态优化和表征的结构。

直接构造或插值失败后重新生成初猜前，先读 [LLM TS 构造](llm_ts_construction.zh-CN.md)。比较保持元素对应的可行映射，检查氢归属、重原子骨架、立体化学和完整成断键集合。较少的键变化只能提示假设。区分同一几何的数值重试与独立初猜。单坐标扫描单调只说明该坐标上的趋势，停止前应复核授权范围内的其他假设。

直接精修需给出初猜接近反应区域的证据，例如路径峰值、受限扫描帧或成断键方向符合预期的构造几何。按[初猜检查](llm_ts_construction.zh-CN.md)把最终输入与反应物及旧候选对比。只改标题、检查点文件名或计算资源不能增加独立的化学证据。

## Root 选择

按**反应拓扑与已有证据**选择候选生成分支，而不是按固定顺序机械降级。最终目标为杂化或
范围分离 DFT 时，优先用高速 **xTB** 预筛或 Code-as-Geometry 构造在数秒内获得高质量初猜，
再直接转入目标 DFT 层级按标准收敛（`Opt=(TS,CalcFC,NoEigenTest)`）精修：

| 反应场景 | 优先分支 | 要点 |
| --- | --- | --- |
| 已知相容 R/P、多坐标耦合重排 | `chemical.neb-xtb@2`（IDPP + CI-NEB） | xTB 级 NEB 只需 xTB 优化后的相容端点，探索期不必先跑昂贵的 DFT `Opt Freq` |
| 1–2 个主导内坐标（成断键、质子转移、扭转） | `chemical.scan-xtb@1`（默认 `sequential` 接力） | 晋升前先检查 `candidate.is_interior_peak`，区分内点峰与边界排斥墙 |
| 插值碰撞、立体电子控制、双分子对接或耦合反应中心 | Code-as-Geometry 脚本（`_shared/ts_geometry_primitives.py`）+ `chemical.geometry-safety@1` + `seed_audit` | 相比繁琐的声明式 `reactive-geometry` / `path-candidates` 包装器更适合灵活构造 |
| 柔性/拥挤复合物或仅给定反应物（R-only）探索 | CREST / 构象与复合物采样 + 机理假设枚举 | 缺少相容产物端点时不能直接使用 QST/NEB |
| 干净相容端点（QST3 另需经检查的初猜） | `chemical.qst-prepare@1` | 可选路径；需要时可设 `scf: "XQC"`；遇 Link 101 失败及时转向 |
| 涉及自旋或电子态跃迁 | `chemical.mecp-gaussian@1` / 交叉点流程 | 经典单势能面 TS 认证不适用 |

QST2/QST3 前，核验原子数量/顺序或显式 mapping、电荷/自旋、端点准备/优化状态、构象
兼容性，并评估是否适合作为同一个基元步骤的假设；给定 R/P 可能跨越多步。
记录为什么该插值能够检验所提出的步骤。

## 不依赖反应专用配方的执行

将假设表达为映射反应物/产物结构、完整的预期键变化、电荷/自旋及相关几何坐标。
从端点准备、候选构造到求解器输入，保持原子身份和顺序。反应名称可以解释假设，
但不是执行前提。

QST2/QST3 使用相容端点准备显式 Gaussian 输入，QST3 还需候选 TS 几何，再经
chemical.gaussian-input 走既有的准备、提交、收集流程。扫描、直接 TS 优化和 NEB
按所选求解器的实际接口声明输入输出。当化学启发构造涉及耦合内坐标、多锚点刚体对接或
反应中心锥化时，可将有界 Code-as-Geometry Python 任务脚本（在已配置科学环境中复用
[_shared/ts_geometry_primitives.py](../../../_shared/ts_geometry_primitives.py)）作为一等工作流，详见
[LLM 过渡态构造与反思](llm_ts_construction.zh-CN.md)；无需为每个反应类型注册新 executor。

振动位移与端点检查依据当前变换定义，不能把某个 helper 固定的成键数、拓扑或电子态
规则套到其他反应。通用执行入口不保证搜索成功或结论成立；保留无法完成的检查和失败
尝试作为证据。

## 记录

先读取并继续当前问题的 Node，候选假设与调查思路写入 plan，变化留在 note 中。只有新研究目标需要独立持续调查和判断时才另建 Node，不按候选或计算步骤拆分。所有 seed 都通过逻辑 Artifact
ID 绑定。关联每个不可变 compute intent，并保留方法/参数。收集后，在有用时把候选坐标、
能量、约束与来源区分清楚，可以保存在同一 note 或 Result 中，不要求每项单独建记录。

畸变几何、原子映射歧义、片段塌陷、意外成键、电子态问题或缺失构象也使用研究记录记录。

## 后续工作

候选仍需科学上适当的优化与表征。对经典 TS，通常要区分以下证据：

- 驻点/收敛证据；
- 虚频模式/反应坐标归属；
- 双向连通性与端点身份；
- 其他电子态、稳健性、立体化学或热化学检查。

复用已有 node_id：观察、科学判据和下一步决策用 research_update 的 note，可复用结论用 research_result，并引用实际收集的材料与局限。同一发现不在两种记录或任务进展中重复抄写。计算完成不等于科学结论成立，也不要求新 Node 或 Result。

已有材料端点可用 `chemical.qst-prepare@1`；有界扫描和 xTB NEB 见
[路径操作](path_search.zh-CN.md)。这些入口不认证端点属于同一个基元步骤。

新 NEB 路径使用 [ASE v2](ase_neb_executor.zh-CN.md)。重启帧按几何、力和反应坐标证据选择，不默认选失败 TS 搜索中最低能量帧；见[搜索恢复](../../validation-energetics/references/search_recovery.zh-CN.md)。
