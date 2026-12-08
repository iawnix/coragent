# candidate-generation 脚本布局

脚本按操作和执行角色分组：

- `scripts/path/` 准备映射端点、QST 输入和候选生成所需的路径合同。IRC 输入准备由
  `validation/scripts/irc_preparation.py` 独立负责，不导入候选生成路径代码。
- `scripts/search/` 编排 QST、受限扫描、梯度证据、路线恢复以及物理尝试诊断（`attempt_diagnostics.py`）。
- [_shared/ts_geometry_primitives.py](../../../_shared/ts_geometry_primitives.py) 提供纯 NumPy 的内坐标放置、刚性片段挂载、Kabsch 多点对齐与中心锥化原语，供 LLM 编写 Code-as-Geometry 任务脚本时复用。
- `scripts/backends/` 将 Gaussian 与 xTB 适配到共享路径合同，不定义科学操作的范围。
- `scripts/neb/` 负责 ASE/NEB 计算循环及 CLI。

脚本根目录不再提供转发入口。Job 和 executor 必须直接引用分类路径，并在 staging
闭包中声明相应的分类模块路径。
