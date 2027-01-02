# 反应搜索任务接口

候选生成和过渡态验证通过同一个已声明的基元步骤接口交换数据。该接口是研究契约，不是按
反应名称建立的工具注册表。

## 输入契约

每个操作接收一个已声明的步骤，包括：

- 已映射的反应物和产物身份、片段与原子顺序；
- 电荷、多重度和电子态声明；
- 显式键变化；涉及氢原子轨迹时还要显式映射氢的变化；
- 带来源 Artifact 和方法元数据的候选或鞍点几何；
- 请求的操作及其证据边界。

输入可以不完整。未解决的反应中心应记录为未解决，不能从几何中静默推断。

## 操作边界

| 操作 | 负责 | 不负责 |
| --- | --- | --- |
| 候选生成 | 构造有界几何、扫描、QST、NEB 或取向样本并记录来源 | 鞍点认证、端点势阱归属或机理结论 |
| 验证（包括 IRC） | 检查驻点、模式、电子态、几何、立体化学和双向连通性证据 | 生成候选或选择方法 |

`reaction-mechanism` 可以通过 Job 调用 Gaussian、xTB 或 ASE 后端；`validation-energetics` 可以准备并
通过 Gaussian 或其它有依据的 runner 执行 IRC，也可以消费受支持后端产生的规范化证据。后端
决定输入和解析边界，操作 Skill 决定科学问题。

## 输出契约

每个操作输出带来源绑定的 Artifact 或 Result，记录已声明步骤、来源身份、方法/后端、设置、
状态、观察到的证据和限制。生成的几何是候选事实；计算成功是执行证据；科学结论只能由操作
自身文档化的证据检查产生。

## 双端点预检

仅有反应物时，可以按明确的假设探索构象、取向或扫描。产物对应和守恒状态保持未确定。不得编造产物，缺少相容端点时不使用 QST 或 NEB。

两侧 XYZ 齐备后，在提出原子映射、TS 初始结构或“输入无效”的停止理由前，必须对实际用于计算的端点文本运行 `chemical.endpoint-balance@1`。该执行器返回带有逐文件哈希和总元素计数的不可变 `chemical-endpoint-balance/1` 报告。`verdict=mismatch` 只表示需要审查的诊断结果。不要在模型上下文中手工统计坐标行来判断元素守恒。任何声称端点原子核不守恒的结论都必须引用该报告。

输入是一个 JSON 对象。`content` 必须是从端点来源捕获的完整单帧 XYZ 原文，包含原子数和坐标。
应通过确定性的文件到 JSON 步骤或 Artifact 读取器填充它，不能在模型回复中重新抄写坐标。
`topology` 使用 `M->N` 格式，并且必须分别与两个数组的长度一致。

```json
{
  "schema_version": "chemical-endpoint-balance-input/1",
  "topology": "2->1",
  "reactants": [
    {"name": "fragment_a.xyz", "content": "2\nfragment A\nC 0 0 0\nH 0 0 1\n"},
    {"name": "fragment_b.xyz", "content": "1\nfragment B\nH 0 1 0\n"}
  ],
  "products": [
    {"name": "product.xyz", "content": "3\nproduct\nC 0 0 0\nH 0 0 1\nH 0 1 0\n"}
  ]
}
```

结果使用 `chemical-endpoint-balance/1` schema，记录每段原文的 SHA-256、逐端点计数、总计数以及
`balanced` 或 `mismatch` 结论。允许开头和结尾空行，但会拒绝截断或多帧 XYZ 文本。
