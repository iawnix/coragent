# LLM 驱动的过渡态构造与反事实反思

[English](llm_ts_construction.md)

当需要依托化学推理主动构造过渡态（TS）候选，而不是只依赖端点盲插值或死板串行编辑时，阅读本指南。本指南明确区分**创造端自由度**（机理重构、Code-as-Geometry 构造、计算前化学自审、多视角视觉审查、物理轨迹归因）与**验证端硬护栏**（`structure-prep`、受检求解器输入与 `validation-energetics`）。

提交前回读全部编辑完成后的求解器坐标，核对映射和元素顺序。用 `ts_geometry_primitives.py` 的 `audit_ts_seed(reference, seed, forming=..., breaking=..., spectators=...)` 检查按映射排列的反应物和候选坐标（Å，原子对从 0 编号）。纳入转移两端及邻近的旁观键，记录距离和带符号的变化量。复核反向变化、未变化和旁观键畸变，修正几何或说明异步运动等例外。容差可调，另查碰撞和绝对目标距离。同一几何仅改变优化参数属于数值恢复。根据轨迹与预期的偏差选择新候选或调整映射。

### 核对写入求解器的初猜

直接精修前，若有明确的键级变化与坐标证据，使用 structure 后端的 `chemical.attempt-diagnostics@1`。将 `initial_coordinates` 设为预期初猜，用准备脚本读取最终文件，在下述诊断输入中增加以下字段。坐标均按声明的原子顺序排列，单位为 Å。

```python
spec["seed_audit"] = {
    "reactant_coordinates": mapped_reactant,
    "gaussian_input": Path("ts.gjf").read_text(),
    "previous_seeds": {"first": earlier_seed},
    "spectators": unchanged_pairs,
}
```

旁观键原子对用零基索引。首次尝试可省略 `previous_seeds`。可选输入文本支持单个 Gaussian 笛卡尔初猜或 QST3 的第三块，长度单位可以默认或显式指定为 Å（如 `Units=(Angstrom,Deg)`）。其他引擎直接将回读坐标写入 `initial_coordinates`。检查 `seed_audit.review_flags`、距离和几何安全性。发现不一致时核对实际求解器文件。刚体对齐后用最大原子位移与 `equivalence_tol`（默认 0.0001 Å）比较。等价几何至多用于数值重试。根据 `seed_audit.hydrogen_issues` 中每个氢的 `atom_id` 和 `reason`，逐个复核声明不完整或方向异常的转移氢映射。通过检查仍需验证原子身份、鞍点和连通性。

## 内容

- [先重构机理，再动坐标](#先重构机理再动坐标)
- [Code-as-Geometry 与反应中心内坐标合成](#code-as-geometry-与反应中心内坐标合成)
- [计算前化学自审与视觉空间审查](#计算前化学自审与视觉空间审查)
- [基于物理诊断的反事实反思修订](#基于物理诊断的反事实反思修订)
- [在 Research Memory 中沉淀可复用 TS 经验](#在-research-memory-中沉淀可复用-ts-经验)

## 先重构机理，再动坐标

在移动任何原子之前，先质疑用户给出的 `R >> P` 是否真的是单个基元步骤：

1. **协同 vs 分步与助剂参与**：这一步如果硬做协同，是否会形成高张力四元环？实际是否更可能经过两性离子/自由基离子对中间体、先互变异构/配体解离，或由 1–2 分子显式水/醇/酸碱构成六元环**质子接力（proton shuttle）**？
2. **正交假说集合**：不要把算力押在单一教科书猜测上，显式提出 2–4 个化学上显著正交的候选：
   - **Hammond 早/晚期**：偏反应物（早期）与偏产物（晚期）的成断键距离组合；
   - **立体电子与进攻面**：背面 vs 正面进攻、Bürgi–Dunitz 进攻角（~105–110°）、反式共平面 vs 顺式消除、周环 *endo* vs *exo*；
   - **构象与非共价预组织**：分子内氢键、大位阻基团遮挡、环的直立键/平伏键（axial/equatorial）进攻；
   - **电子态与自旋态**：闭壳层单重态 vs 开壳层双自由基/三重态，以及竞争质子化态。
3. 在提交重计算前，将竞争假设和能够证伪它们的观测预测写入所属 Node 的 plan/notes。

## Code-as-Geometry 与反应中心内坐标合成

**不要**凭空手写多原子 TS 的裸笛卡尔坐标 `(x, y, z)`，也**不要**把反应物/产物笛卡尔坐标直接取平均。应把化学意图表达为**内坐标与局部坐标系**，写成一段有界的短 Python 任务脚本，通过通用 Job 执行（`--script <work_dir>/build_ts.py --backend structure`）：

- 始终以已优化的单体或反应物/产物坐标为底稿，保持所有旁观键长、键角与环骨架的物理内部几何。
- 直接复用 [_shared/ts_geometry_primitives.py](../../../_shared/ts_geometry_primitives.py) 中的纯 NumPy 原语（使用 `--script <work_dir>/build_ts.py --backend structure` 运行时需附带 `--dependency <plugin-root>/_shared/ts_geometry_primitives.py=ts_geometry_primitives.py` 随脚本暂存，或编写等价的 NumPy/RDKit 解析几何代码）：
  - `place_internal(a, b, c, distance, angle_deg, dihedral_deg)`：按精确 Z-matrix / NeRF 内坐标（键长 `r`、键角 `∠`、二面角 `φ`）放置反应中心原子。
  - `mount_fragment(fragment_coords, anchor_idx, axis_vector_local, target_anchor, target_axis, twist_deg=0.0, ref_vector_local=None, target_ref=None)`：通过纯刚体旋转+平移把优化好的片段挂载到反应中心锚点和轴线上，零内部畸变（例如保持 HO₂ 的 O–O–H 弯折角，同时令供体–H–受体转移轴接近共线）。
  - `kabsch_align(mobile_coords, anchor_indices, target_points)`：多锚点刚体对齐，将片段同时拟合到 2 个及以上成键目标位点（适用于 Diels–Alder、1,3-偶极环加成、双齿配位和多点氢键 TS），并返回锚点 RMSD。
  - `pyramidalize_center(coords, center_idx, neighbor_indices, apex_direction, out_of_plane_deg, neighbor_groups=None)`：将 SN2 中心碳平面化（`0°`）或将羰基碳略微锥化（`12–20°`），同时刚性带动各取代基。
  - `connected_mobile_group(num_atoms, edges, fixed_idx, mobile_seed_idx)`：按分子键图自动推导非环移动取代基索引，避免手工列原子 ID 时漏原子或误扯断环。
- 每个脚本生成的候选都必须先经 `structure-prep`（`chemical.geometry-safety@1`，`profile: "ts_candidate"`，显式给出 `reaction_pairs` / `bonded_pairs` / `reference_coordinates`），再交给 `chemical.qst-prepare@1`（作为 QST3 `guess`）、`chemical.scan-xtb@1`（短程受限预松弛）、`chemical.neb-xtb@2`（自定义 `images`）或直接 TS 优化（`chemical.gaussian-input@1` / `chemical.pyscf@1` / `chemical.cf22d@1`）。

## 计算前化学自审与视觉空间审查

在投入昂贵 DFT 算力前，对候选集合做一次显式的**化学自我批判（或独立审稿）**，逐项检查五个问题：

1. **立体电子匹配**：孤对电子 / $\pi$ 轨道 / $\sigma^*$ 轴方向是否与声明的成断键一致？
2. **空间位阻遮挡**：邻位大基团、轴向氢或旁观芳环是否挡住了假想进攻面？
3. **Hammond 自洽性**：设定的成键/断键长度是否与预期吸放热（早/晚期 TS）相符？
4. **片段完整性**：旁观键长、键角、芳环平面或非反应手性中心是否出现意外畸变？
5. **视觉审查**：遇到成环、拥挤催化剂、多片段复合物或失败重启帧时，用 `chemical.render@1` 渲染出 `geometry.png` 并直接查看图片。视觉审查能立刻暴露坐标表里难以察觉的穿环、受阻进攻面和偏移质子。

未通过自审的候选应先修订或淘汰，再提交昂贵的鞍点优化。

## 基于物理诊断的反事实反思修订

当 TS 优化、QST、扫描或 NEB 失败、坍缩或出现无关虚频时，**先读懂物理轨迹再改构**，不要盲目重投或机械切换路线。

提交、环境或输入故障先查原始诊断。没有键变化的构象或扭转问题应检查实际坐标轨迹。缺少键变化或几何帧时跳过本工具，不得编造键变化。

两者齐备时，准备 `chemical-attempt-diagnostics-input/1` JSON 并运行 `chemical.attempt-diagnostics@1`，输入包括：

- `atom_ids`、`elements` 与声明的 `bond_changes`（`atoms`、`before`、`after`）；
- `initial_coordinates`、`final_coordinates` 和/或 `trajectory_coordinates`（优化/扫描/NEB 帧，单位 Å）；
- 可选 `gradients`（末帧笛卡尔 `dE/dR`）、`energies_hartree`、`max_forces`、`frequencies_cm-1`、`normal_modes`（各模式 N×3 笛卡尔位移）、`tracked_coordinates`（关键键角/二面角）与 `electronic`（`s2_actual`、`s2_expected`、`scf_converged`、`opt_converged`）。

```text
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.attempt-diagnostics --version 1 --input input=<work_dir>/diag.json --input-artifact <source-ref> --output <work_dir>/diag-request.json
```

读取收集到的 `results/result.json`（`chemical-attempt-diagnostics/1`），在启动下一次 Job 之前先写出**物理归因 + 反事实修订**：

- **全部成断键向反应物退缩**（`all_bond_changes_receding_toward_reactant`）：猜测可能偏早或未跨上反应势垒脊——缩短成键距离、拉长断键距离或将反应中心向产物侧略微锥化。
- **全部成断键滑向产物**（`all_bond_changes_advancing_toward_product`）：猜测偏晚——将反应进度拉回偏早区间，或沿势垒脊做短程受限扫描。
- **旁观基团/扭转主导虚频**（`spectator_imaginary_mode_present` 且 `reaction_center_fraction` 偏低）：沿该模式位移或调整问题二面角/构象，或在 xTB 中短时冻结反应坐标以松弛旁观碰撞后再重算 Hessian。
- **出现非预期旁观键变化**（`unexpected_spectator_geometry_shift`）：发生了非目标副反应（如错误氢转移或意外开环）——调整进攻面、初始间距或重新审视基元步骤假设。
- **自旋污染偏高**（`elevated_spin_contamination`）：优先复核电子态（破缺对称单重态、三重态或电荷/多重度），而不是只调几何。

将物理归因、改变的变量和预算消耗记入所属 Node 的 note，并遵循[搜索恢复](../../validation-energetics/references/search_recovery.zh-CN.md)；当化学证据已经证伪当前基元步骤假设时，直接修订机理而不是机械轮换搜索路线。

## 在 Research Memory 中沉淀可复用 TS 经验

每当一个 TS 候选走通完整 `validation-energetics`（或暴露出决定性的几何/机理陷阱）时，在所属 Node 中记下一条简短、可供 `research_search` 后续检索的 note 或 Result：

- 反应基序、电子态与环境条件；
- 顺利收敛的关键成断键归一化距离比（相对共价半径和）以及关键键角/二面角；
- 遇到的典型失败模式（例如四元环直接猜测塌陷，引入 1 分子水质子接力后收敛）以及起作用的反事实改动。
