# Recoverable local research example / 可恢复的本地研究示例

This source-only Durable plugin runs a small, real numerical experiment through
Core services. It integrates x² over [0,1] with the midpoint rule at 32, 64 and
128 intervals, independently checks the analytic error and convergence rate,
retains the collected evidence, and proposes Task completion. It uses no model
API of its own and imports no Core internals.
The computation script is first retained as an immutable Artifact, then staged
as a declared Job input with its digest and Artifact identity.

## Run / 运行

Install into a development installation, then open a **new research session**:

```sh
./install.sh plugin install examples/plugins/research-loop --install-root /absolute/coragent
```

The configured default execution target must be local and able to run the
installation's Node executable. Configure/start the local Qrun scheduler using
the normal installation instructions. The plugin does not install a scheduler
or change execution configuration. No scientific Python environment is needed.
Run through the normal CoRAgent Host with Job Manager enabled: the session
backend alone does not observe scheduler completion or release a Job wait.

Ask the agent:

> 请运行 research-loop 的本地中点积分示例：在 32、64、128 个区间上计算 x² 在 [0,1]
> 的积分，检查误差与收敛阶数，保留原始输出并报告结论。

The plugin contributes two tools (the Host namespaces their names):

| Tool | Parameters | Behavior |
| --- | --- | --- |
| `start` | `source_submission_ids`: actual user submission IDs from runtime context | Create the dedicated Task and research Node, bind the default local target, submit/recover the Job. |
| `finish` | `user_task_id`: the returned Task ID | Collect/recollect that Job, read its Artifact, verify the numbers, publish/reuse the Result, and propose completion. |

Use a dedicated session for this example. The tools reject unrelated tasks,
changed criteria and stopped/completing tasks. They do not silently replace an
existing user objective. On `waiting`, finish the turn; Task Controller owns
the wait and continuation. On `completion_proposed`, report the finding,
limitations and returned evidence references. The final response must be
recorded before Task Controller marks the task completed.

## Recovery / 恢复

业务状态都保存在 Core 中：Task 保存原始要求和研究 Node 绑定，Job 保存提交与收集回执，
Artifact 保存输出，Research 保存 Result。插件没有自己的数据库、后台轮询器或任务状态机。

`start` 与 `finish` 用 Task ID、Node ID 派生同一个业务 `request_id`，并提交相同参数。
Core 找到已有 Job 回执后返回原作业；这与 Core API 的单次调用 `{key}` 去重是两层机制。
`finish` 可重复收集原 Job，并在已有匹配 assessment 时复用 Result。
如果提交结果不确定、参数变化或原作业失败，工具报错并要求检查；不会换一个请求 ID 重算。

The automated acceptance uses the real installed plugin, Worker, Python backend,
Job Manager ticks and Qrun queue. Job Manager runs independently of the Worker;
Task Controller consumes its persisted observations to release waits.
A local deterministic model chooses the tools; only Qrun's
systemd process launcher is replaced in the isolated test environment.
Test-only wrappers pause immediately after a successful Core call, and the
driver sends `SIGKILL` to the Worker:

| Scenario | Boundary | Required outcome after restart |
| --- | --- | --- |
| Baseline | No interruption | One Job, one execution, one Node, one Result, verified completed Task. |
| Submitted | `job_start` committed; plugin has not received its return value | The Job finishes while the Worker is down; recovery retains the original Job and Task. |
| Collected | `job_collect` committed; no research Result published | Recovery reuses the collected Artifacts, publishes one Result, then completes acceptance. |

Every scenario also reopens the completed session. The output `executions.txt`
records entry to the computation; tests require exactly one line. Verification
checks actual numerical output against the independent expression
`1/3 - 1/(12*n*n)` and checks error ratios of four. A successful process exit
alone is insufficient. Corrupt, missing and wrong-grid values are rejected.

From the repository root:

```sh
python3 -B tools/test/runner.py check --files \
  tests/node/research-loop-example.test.mjs \
  tests/node/native/research-loop-recovery.test.mjs \
  tests/unit/test_plugin_examples.py
```

Tests use fake credentials, loopback networking and runner-managed private
directories under `local_debug/`. The runner audits process cleanup. Never copy
test artifacts or logs into this plugin, a release, or external services.

## Scope / 边界

这是一个完整工作流与两个指定中断点的验收样例，不是研究能力基准，也不是 Memory 消融结果。
它不承诺任意指令边界上的 exactly-once；例如 Node 创建与 Task 绑定之间的中断、并发修改同一
Node、以及验收 Artifact 创建后的中断，不在这两个恢复场景的覆盖范围内。保留业务回执并检查
状态是恢复的前提，不能把所有外部副作用视作可安全重试。

See [Core services API](../../../docs/PLUGIN_CORE_API.md) and
[中文 API 文档](../../../docs/PLUGIN_CORE_API.zh-CN.md).
