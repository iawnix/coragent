---
name: candidate-generation
description: 根据映射端点、反应坐标和结构证据构建并搜索过渡态与反应路径候选几何。
---

# 过渡态候选生成

[English version](SKILL.md)

## 脚本路由

按 executor ID 查看[操作入口](references/commands.zh-CN.md)，再读取本 Skill 中对应的输入与验证合同。普通调用不需要阅读源码；`scripts/` 中未列出的文件是内部辅助模块。

把反应假设转成可供 TS 或路径求解器搜索的几何时使用本 Skill。输入是一个有映射的基元步骤：反应物/产物或片段、键变化、电荷、多重度、相关构象，以及进攻方向、质子转移或立体化学证据。输出是带方法、约束、来源帧和下一项验证动作的候选集合。

## 方法选择经验

- **LLM 驱动的 Code-as-Geometry / 反应中心内坐标合成**：当反应涉及耦合坐标、成环、周环对齐、立体电子控制或溶剂/质子接力，使端点插值或串行编辑过于脆弱时，作为一等方案使用。基于已优化片段与 [_shared/ts_geometry_primitives.py](../_shared/ts_geometry_primitives.py) 编写有界 Python 任务脚本（`--script <file.py> --backend structure`），做计算前化学自审与视觉审查（`chemical.render@1`），再过 `geometry-preflight`；详见 [LLM 过渡态构造与反思](references/llm_ts_construction.zh-CN.md)。
- **QST2**：映射的反应物和产物几何可靠、步骤近似单一平滑重排时使用；保持原子顺序、电荷和自旋一致。
- **QST3**：端点可靠但反应中心需要中间猜测时使用；提供显式映射的 TS 样几何，避免任意插值替你选择机理。
- **反应姿态 + 受限扫描**：分离片段、缔合、取代、环加成、质子转移或进攻方向不清楚时使用。生成多个面/距离，再用 `chemical.scan-xtb@1` 或 `chemical.scan-gaussian@1` 松弛成键/断键坐标。
- **松弛一维/二维扫描**：一两个距离、角或二面角控制事件且端点不足以定位势垒时使用；把高能或曲率改变的帧作为 TS 种子。
- **NEB**：两个端点极小点已知、路径包含多个耦合坐标时使用；用 `chemical.neb-xtb@2` 或 `chemical.neb-gaussian@2`，再把路径最高区域交给 TS 优化。
- **直接 TS 优化**：已有虚频方向、旧 TS、文献几何或可靠 QST/扫描/脚本帧时使用；用 `chemical.gaussian-input@1` 或 `chemical.cf22d@1` 的 TS 任务。
- **构象/姿态枚举**：扭转角、进攻面或片段取向是主要不确定性时，先用 CREST 或 `reactive-geometry`。

动坐标前先质疑给定的 `R >> P` 是否真是单一基元步骤（考虑分步中间体、显式溶剂/质子接力与电子/自旋态）。在 validation 或能量证据真正区分前，保留 2–4 个在位点、进攻面、早/晚期、构象和机理上正交的假设。扫描极大值、NEB 图像、QST 插值和脚本构造几何都只是候选/重启帧，经过 `validation` 后才可形成 TS 结论。

不要对端点笛卡尔坐标直接取平均，也不要凭记忆手写多原子 TS 的裸笛卡尔坐标。先建立原子映射和共同坐标系；用内坐标/局部坐标系合成、映射 QST 准备器或反应姿态/路径方法构造，检查接触、片段完整性和（结构复杂时的）渲染图后再交给 Gaussian 精修。

## 推荐闭环

1. 框定基元步骤：明确原子映射、成键/断键、电子态与竞争机理假设（协同 vs 分步/溶剂协助、进攻面、早/晚期 TS）。
2. 构造 2–4 个正交候选：选用 Code-as-Geometry（`ts_geometry_primitives.py`）、`chemical.reactive-sites@1`/`chemical.reactive-pose@1` 或 `chemical.path-candidates@1`（`chemical.qst-prepare@1`）；提交重计算前做立体电子/位阻自审，复杂三维几何先用 `chemical.render@1` 渲染核查。
3. 通过 `geometry-preflight` 后运行扫描、梯度、QST、NEB 或直接 TS 优化，检查收敛、反应中心距离和路径帧。
4. 失败、坍缩或出现无关虚频时，先运行 `chemical.attempt-diagnostics@1` 查看成断键漂移、受力趋势、虚频原子参与度与意外旁观变化，写出物理归因与反事实修订方案，再配合 `chemical.search-recovery@1` 做路线纪律控制。
5. 保留若干化学上不同的帧，附上来源 digest，交给 TS 优化和 `validation`。
6. 将可复用的几何特征与失败教训记入 Research Memory，供后续 `research_search` 检索复用。

## 已注册操作

`chemical.path-candidates@1`：映射 QST/路径输入；`chemical.qst-prepare@1`：QST2/QST3；`chemical.scan-xtb@1`、`chemical.scan-gaussian@1`：受限松弛扫描；`chemical.gradient-xtb@1`、`chemical.gradient-gaussian@1`：梯度/路径计算；`chemical.neb-xtb@2`、`chemical.neb-gaussian@2`：ASE NEB v2；`chemical.attempt-diagnostics@1`：面向反事实修订的轨迹/受力/虚频/旁观变化诊断；`chemical.search-recovery@1`：搜索失败后的证据驱动下一路线决策。

两个 QST 准备入口共用 [_shared/gaussian_input.py](../_shared/gaussian_input.py) 的笛卡尔序列化器。生成后自动回读并核对电子态、元素顺序和坐标；向准备器提供显式原子映射，生成过程保留这一顺序。将生成的 `.gjf` 交给 `chemical.gaussian-input@1` 检查并准备，再用 `job_start` 提交其准备好的请求。

方法判据见 [candidate_generation.zh-CN.md](references/candidate_generation.zh-CN.md)，路径操作见 [path_search.zh-CN.md](references/path_search.zh-CN.md)，QST 和 NEB 细节见对应 reference。姿态构建使用 [reactive-geometry](../reactive-geometry/SKILL.zh-CN.md)，鞍点/IRC 证据使用 [validation](../validation/SKILL.zh-CN.md)。

## Further references

- [ase neb executor.zh CN](references/ase_neb_executor.zh-CN.md)
- [path preparation.zh CN](references/path_preparation.zh-CN.md)
- [reaction task interface.zh CN](references/reaction_task_interface.zh-CN.md)
- [script layout.zh CN](references/script_layout.zh-CN.md)

昂贵搜索前先读[方法选择](../method-selection/SKILL.zh-CN.md)，区分探索与精修。复用已验证结构和失败证据，用实际映射几何、二面角及立体化学去重，不能把文件名或随机初始结构当成不同构象。不要预设每个起始构象必须有独立反应 TS：区分构象转化到可反应盆地的路径与不同成键鞍点，候选先通过几何检查再精修。
