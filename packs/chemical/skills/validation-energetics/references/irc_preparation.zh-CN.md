# IRC 输入准备

IRC 输入准备属于过渡态验证：从已验证的鞍点检查点准备正向和反向输入，不生成候选，也不认证鞍点。

所选 ts.gjf 通过 `chemical.gaussian-input@1` 执行，收集 `results/ts.chk`，保持相同的
方法、基组、电荷/自旋和资源，并使用 `--validation saddle`。检查原始输出和振动模式
证据后，使用收集的检查点准备 IRC：

```text
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.path-irc --version 1 --input spec=<branch-spec.json> --input checkpoint=<collected-ts.chk> --input-artifact <branch-spec-ref> --input-artifact <checkpoint-ref> --output <work_dir>/irc-request.json -- --max-points 50 --step-size 10 --recalc 10
```

默认参数（`LQA, CalcFC, MaxPoints=50, StepSize=10, Recalc=10`）兼顾常规基元步骤的速度与稳健性，默认采用 `LQA` 积分器以避免 Gaussian 默认 HPC 校正器在平坦势能面发散（`Maximum number of corrector steps exceeded`）；仅在有明确数值诊断依据时再用 `--algorithm hpc` 或 `--algorithm gs2`。对尚未初筛的鞍点候选，在投入双向 IRC 之前先检查虚频位移向量（必要时先跑轻量 ±虚频位移优化），尽早排掉扭转或偏离反应中心的假 TS。若路径已平稳离开鞍点并朝两侧势阱下降至 `MaxPoints` 截断，直接对最后接受的末端几何跑无约束端点 `Opt Freq`，并用 `chemical.irc-check@1 --policy endpoint_relaxation` 验证连通性，避免反复 `IRC=Restart` 或盲目积分上百个 IRC 点。对于双分子缔合/解离反应，气相 IRC 天然先收敛到非共价复合物盆地而非无穷远分离碎片，应按子图/碎片身份与目标分离物种比对，而非指望单条 IRC 拉到无穷远。

显式编写 IRC 输入时，必须将检查点依赖暂存为明确的 `.chk` 文件名（例如 `--dependency <collected-ts.chk>=ts.chk` 搭配 `%oldchk=ts.chk`，不要直接引用无 `.chk` 后缀的原始产物 payload 路径，以免触发 Gaussian `l1.exe` 段错误）；非 `Restart` 的 IRC 路由必须包含力常数来源（`CalcFC`/`RCFC`/`ReadCartesianFC`/`ReadFC`/`CalcAll`/`FCCards`），且步数上限选项使用单数 `MaxCycle=N`（不是 `MaxCycles=N`）。

IRC 准备接收相同的显式变换契约，不依赖端点几何策略。它保留检查点原始字节及摘要，
用 CalcFC 和 Geom=AllCheck 写 forward.gjf/reverse.gjf，在检查点几何上重新计算 Hessian，
不解析二进制检查点，也不复用存储的 Hessian。必须核对检查点的原子顺序、方法、电荷/自旋
和生产证据。先提交并收集输入准备 Job，
再按 Gaussian Skill 分别运行两方向输入，暂存 ts.chk，使用 `--validation irc`。

用 `chemical.gaussian-evidence@1` 和 `chemical.irc-check@1` 分析收集的路径，关联选定的来源鞍点和映射端点材料。详见[通用检查](general_checks.zh-CN.md)。
