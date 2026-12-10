# IRC 输入准备

IRC 输入准备属于过渡态验证：从已验证的鞍点检查点准备正向和反向输入，不生成候选，也不认证鞍点。

所选 ts.gjf 通过 `chemical.gaussian-input@1` 执行，收集 `results/ts.chk`，保持相同的
方法、基组、电荷/自旋和资源，并使用 `--validation saddle`。检查原始输出和振动模式
证据后，使用收集的检查点准备 IRC：

```text
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.path-irc --version 1 --input spec=<branch-spec.json> --input checkpoint=<collected-ts.chk> --input-artifact <branch-spec-ref> --input-artifact <checkpoint-ref> --output <work_dir>/irc-request.json -- --max-points 150 --step-size 10 --recalc 15
```

默认参数（`MaxPoints=150, StepSize=10, Recalc=15`）兼顾常规基元步骤的收敛可靠性与计算开销。首轮建议保持标准步长 `StepSize=10`，**仅在**原始日志出现校正步发散、势能面陡峭或震荡时再缩小 `--step-size`（如 `5`）或加密 `--recalc`（如 `5–10`），避免一开始就采用过小步长造成数倍算力浪费。若路径在平滑下降途中触发 `MaxPoints` 截断，先检查末端几何再决定继续延伸或端点弛豫。

IRC 准备接收相同的显式变换契约，不依赖端点几何策略。它保留检查点原始字节及摘要，
用 CalcFC 和 Geom=AllCheck 写 forward.gjf/reverse.gjf，在检查点几何上重新计算 Hessian，
不解析二进制检查点，也不复用存储的 Hessian。必须核对检查点的原子顺序、方法、电荷/自旋
和生产证据。先提交并收集输入准备 Job，
再按 Gaussian Skill 分别运行两方向输入，暂存 ts.chk，使用 `--validation irc`。

用 `chemical.gaussian-evidence@1` 和 `chemical.irc-check@1` 分析收集的路径，关联选定的来源鞍点和映射端点材料。详见[通用检查](general_checks.zh-CN.md)。
