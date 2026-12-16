# dev 逻辑缺陷补充审查（2026-12-16）

审查对象：`dev`，`0b49d603d40867dfd19dd58c48e7b55f4dec0a7c`。本次承接[上一轮审查修复](dev-fixes-2026-12-15.zh-CN.md)，确认 4 项新增问题：1 项 P1、3 项 P2。本文记录缺陷、复现条件与修复建议，不包含产品代码修复；对应修复与验收见[修复与验收对照表](dev-fixes-2026-12-16.zh-CN.md)。

## 范围与验证边界

重点检查任务取消、首次响应恢复、执行计划资源计算及可选插件执行目录的异常隔离，同时审读结果收集、Artifact 和模型限流修复后的相关路径。

任务控制探针执行实际 reconciler、输入 admission 和执行计划代码，使用内存状态及模拟依赖；其中 Pi 文档定义和持久化事务使用替身，不代表完整 Host/Worker 或真实调度器的端到端验收。插件探针使用真实发现与目录校验入口，以及资源摘要合法的合成插件。

未访问真实模型、远程集群或发送邮件。报告仅包含源码分析、合成场景说明与测试汇总，不附原始日志、数据库、凭据或私有测试文件。

## L01 · P1 · 未确认的取消请求进入仅观察路径，故障恢复后不再重试取消

位置：[controller-reconcile.mjs](../../apps/agent/tasks/controller-reconcile.mjs)，`settleCancellations()`，基线第 98–114 行。上游行为见 [external.py](../../backend/src/research_agent/jobs/external.py)，`ExternalJobPlatform.cancel()`，第 347–363 行。

用户取消 Task 并指定 `jobs=cancel` 后，控制器先调用 `job_cancel`。外部平台在取消调用发生网络错误、超时或未获确认时返回 `state=unknown`，不一定抛出异常，也不一定已写入取消确认记录。控制器却将任何非终态返回从 `pending` 移到 `uncertain`；以后对这些 Job 只调用 `job_status`。

因此，若第一次取消根本没有送达，网络恢复后 Job 仍处于 running，控制器会一直查询状态而不再尝试取消。Task 已显示 cancelled，但用户要求终止的计算仍可持续占用资源。

复现：模拟第一次 `job_cancel` 返回 unknown，后续状态查询返回 running，而再次取消可以成功。连续执行四轮取消收敛逻辑，实际只有一次取消和三次状态查询，Job 仍为 running，仍留在 uncertain 队列。

覆盖缺口：现有 `unknown cancellation stays explicit and reconciles the terminal receipt after recovery` 用例直接把后续状态设置为 cancelled，仅验证取消实际已生效的场景；抛异常的重试用例也不能覆盖平台将故障转换为 unknown 的行为。

修复方向：区分“取消已确认、等待终态”与“取消尚未确认”。未确认请求应保留可重试责任，利用平台已有的取消确认记录和稳定 Job 身份进行幂等重试；已确认请求继续观察即可。补充取消请求未送达、响应丢失、已确认但仍运行及跨重启恢复用例。

## L02 · P2 · 已完成项目仍计入资源占用，追加计划依赖列表顺序

位置：[execution-plan.mjs](../../apps/agent/tasks/execution-plan.mjs)，`resolveExecutionPlan()`，基线第 84–101、137–140 行。

计划遍历会无条件将每个项目的 CPU、内存和 GPU 需求加入 `assigned`，包括已经完成的历史项目。后续自动放置项目使用调度器的当前 free 减去这个累计值，导致已经释放的资源再次被扣除。运行中项目也需要避免与调度器当前占用重复计算。

复现：唯一候选目标当前空闲 2 CPU、1024 MiB；保留一个已完成、需求同样为 2 CPU、1024 MiB 的项目 A，再追加需求相同的项目 B。按 `[A, B]` 提交会报 `No permitted candidate`；仅改成 `[B, A]` 就能成功，资源观测和项目内容均相同。

影响：在保留已提交／已完成项目的契约下，正常追加计划可能被错误判定为资源不足，且结果受列表顺序影响。

修复方向：明确调度器 free 与本轮规划预留的边界，排除已完成项目，避免把已由调度器计入占用的 Job 再扣一次。验收应覆盖已完成项目后追加、运行中项目、项目顺序变化，以及 CPU／内存／GPU 的一致行为。

## L03 · P2 · 首次响应恢复成功后丢失收敛标记，下一轮重新进入恢复

位置：[controller-reconcile.mjs](../../apps/agent/tasks/controller-reconcile.mjs)，`reconcileInitialSubmission()`，基线第 372–413 行；幂等返回路径见 [input.mjs](../../apps/agent/runtime/admission/input.mjs)，第 79–87 行。

首次用户响应因暂时性模型故障失败、且尚未创建 Task 时，控制器会提交内部重试。重试成功后只将 `initial_recovery` 清空，没有留下原始提交已恢复的持久事实。若成功回复没有创建 Task，例如直接回答一个简单问题，下次 reconcile 仍会读取原始 unanswered 提交，再次创建恢复记录。

新记录重用 `initial-retry:<原提交>:1`。输入 admission 返回已有提交的幂等结果，并跳过 `afterAdmission`；新恢复记录的 `retry_submission_id` 因而保持 null，无法重新关联成功结果，之后继续尝试同一请求并唤醒 harness。

复现：原始提交返回可重试的 503，内部重试成功且没有创建 Task。首次收敛后记录确实为 null；下一轮又出现恢复记录，后续重复提交无法使其结束。提交总数保持两个，说明幂等机制阻止了重复模型执行，但未阻止错误恢复状态与重复唤醒。

覆盖缺口：既有首次响应恢复用例只断言成功收敛后的 null，没有继续运行后续轮次。

修复方向：持久记录该原始提交已由哪次成功重试完成，或依据成功后继提交判断恢复已结束。验收应在成功后继续多轮 reconcile，并覆盖控制器重启、第二次或更晚重试成功，以及新的用户输入。

## L04 · P2 · 可选插件目录的 Schema 错误突破非严格模式隔离

位置：[execution_catalog.py](../../backend/src/research_agent/application/execution_catalog.py)，`installed_catalogs()`，基线第 144、167–173 行。

目录校验调用 `_VALIDATOR.validate(catalog)`，但隔离可选插件的异常处理只捕获 `OSError` 与 `ValueError`。JSON Schema 的 `ValidationError` 不属于这两类，导致 `strict=False` 时仍整体抛错，不会将该插件记为 unavailable 后继续加载其他目录。

插件发现阶段核验声明文件存在及资源摘要，并不验证执行目录内容的 Schema，因此资源完整性通过并不能排除这一输入。

复现：两个合成插件的资源摘要均合法，一个目录结构正常，另一个把 `executors` 写成字符串。真实 `discover_plugins()` 能发现二者；随后 `installed_catalogs(strict=False, diagnostics=...)` 抛出 `ValidationError`，没有记录预期的不可用插件诊断。

影响：单个可选插件的格式错误会使正常插件的执行器查询和准备入口也失败。

修复方向：显式捕获 Schema 校验异常并沿用插件级隔离；严格模式及核心目录仍应失败。补充“正常插件 + Schema 错误插件”的组合用例，并验证诊断、正常目录可用性和严格模式行为。

## 既有回归测试结果

针对审查基线，通过统一运行器执行：

```sh
python3 -B tools/test/runner.py check --files \
  tests/node/native/execution-plan.test.mjs \
  tests/node/native/task-controller-races.test.mjs \
  tests/node/native/task-controller.test.mjs \
  tests/unit/test_dev_audit_remediations.py \
  tests/unit/test_plugin_bindings.py --workers 2
```

| 检查 | 结果 |
| --- | --- |
| static | passed |
| fast（所选文件） | 11 项通过，0 失败／错误／跳过 |
| native-pi（所选文件） | 122 项通过，0 失败／跳过 |
| 运行器 cleanup | passed |

133 项既有测试全部通过，但没有覆盖上述触发条件。四项缺陷另以定向合成探针确认；本轮未将探针加入永久测试套件，也未运行全部仓库测试。手工临时目录已删除，测试运行器完成进程清理。
