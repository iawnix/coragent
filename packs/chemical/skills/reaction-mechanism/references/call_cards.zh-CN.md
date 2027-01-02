# 调用卡片

这些卡片说明工具选择和结果解释。将路径替换为 `research_create` 或 `research_read` 返回的绝对
`work_dir`，提交请求时绑定输入 Artifact。

## 分析已映射的反应位点

当已有 `chemical-material/1` 和显式原子映射键变化时使用：

```text
chemical.reactive-sites@1
input=input.json
```

将下列示例中的材料占位对象替换为收集到的完整 `chemical.material@1` 输出，保留 `atom_order`、`arrangement` 和 `fragments`。示例假定局部原子 ID 为 C、F、Cl，实际使用时读取材料中的 ID。

```json
{
  "schema_version": "chemical-reactive-sites/1",
  "material": {"schema_version": "chemical-material/1"},
  "bond_changes": [
    {"atoms": ["C", "F"], "before": 0, "after": 1},
    {"atoms": ["C", "Cl"], "before": 1, "after": 0}
  ],
  "reaction_family": "sn2"
}
```

把返回的 `sites[*].hypotheses` 作为取向生成的显式备选。`opposite_face` 是探索用备选，不表示
反应一定具有立体化学歧义。

## 生成反应取向

本例只有一个成键对。选取返回的 `site`，复用生成它的原始 `material` 并核对 `material_sha256`。在同一坐标系构造 `chemical.reactive-pose@1` 输入。单原子移动片段只需一个扭转角。

```python
h = site["hypotheses"][0]
pose = {
    "schema_version": "chemical-reactive-pose/1",
    "material": material,
    "bond_changes": [{"atoms": site["reaction_center"]["forming_pair"], "before": 0, "after": 1}],
    "sampling": {"direction": h["direction"], "cone_degrees": h["cone_degrees"],
                 "distances": [[h["distance_angstrom"]]], "twists": [0]}
}
```

检查接受和拒绝的取向，反面进攻可能因碰撞被拒绝。下方扫描的材料使用选中取向的 `candidates[i].material`，保留来源 Artifact。

## 约束预优化

使用 `chemical.scan-xtb@1`，设置一个扫描轴和一个目标值，在保留反应坐标的同时放松取向。扫描轴
使用局部原子 ID：

```json
{
  "schema_version": "chemical-scan-input/1",
  "material": {"schema_version": "chemical-material/1"},
  "settings": {
    "method": "gfn2", "threads": 2, "timeout_seconds": 600,
    "solvent_model": "gas", "solvent": null, "opt_level": "tight",
    "force_constant": 1.0
  },
  "axes": [{
    "kind": "distance", "atoms": ["C", "F"],
    "values": [2.2], "unit": "angstrom", "tolerance": 0.08
  }]
}
```

检查 `points[*].actual`、`deviations`、`status`、`energy_hartree` 和 `evidence`。点失败或塌缩时，
调整取向、构象或约束假设；不要把它当作反应不可能的证据。交给 QST 或 NEB 时保留受限几何的
候选来源。

## 继续路径搜索

已有产物映射和 guess 对应关系时使用 QST；主要不确定性集中在一两个坐标时使用受限扫描；只有
端点相容且初始图像保留预期反应中心变化时才使用 ASE NEB。具体参数见[路径搜索](path_search.zh-CN.md)。

## 通用 Job 调用

用通用 executor CLI 准备声明的执行器，再将 `request_file`、`request_sha256` 和 `node_id` 提交
给 `job_start`。不要用控制面 Python 直接调用科学脚本。收集终态结果并检查后，再选择下一条假设。
