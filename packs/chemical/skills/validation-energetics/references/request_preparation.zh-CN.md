# 准备科学 Job 请求

先根据方法 Skill 的指导选择软件绑定，并按`execution-platforms` Skill (loaded by name from Core)绑定 Task 的平台与调度入口。Skill 提供预设入口时，准备命令为 `--config "$CORAGENT_JOB_CONFIG" --executor <id> --version <版本> --input <角色>=<文件>`，`--` 后放 runner 参数。准备器继承 Task 的执行目标，暂存已声明资源并保留模块路径。目标 Python 来自主 `config.toml` 的软件绑定，`CORAGENT_JOB_CONFIG` 指向生成的执行输入。

查看 runner 参数用 `"$CORAGENT_PYTHON" -m research_agent.application.executors --executor <id> --version <版本> --help`。它读取已固定的 CLI 契约，不执行科学计算或连接计算目标。固定的输入、输出、可执行文件参数由准备器提供。

不清楚入口 id 时，`executors --list --skill chemical/gaussian` 或 `--list --backend <绑定>` 提供简短索引；诊断需要完整声明时加 `--details`。该索引只包含预设入口，不代表全部方法或软件。可选的 `--config … --platform …` 只显示入口的绑定是否已配置，不做实际探测。实际软件检查见[定向环境检查](runtime_environment.zh-CN.md)。没有预设入口时，可使用下述任务专用脚本，或通过通用 Job 运行原生命令。

保留准备请求中的 request_id；同一次提交恢复时复用它，不因工具响应丢失而生成新 ID。明确重算时生成新请求。

执行显式 Gaussian 输入时，用 `--executor chemical.gaussian-input --version 1 --input input=<file>` 替代 `--input geometry=<file>`。
通过 `--dependency /absolute/source.chk=previous.chk` 暂存检查点或包含文件，
目标名称须匹配 `.gjf` 内的相对引用。用 `--collect results/ts.chk` 要求收集可供后续复用的检查点。
这些参数放在 `--` 前；`--validation saddle` 或 `--validation irc` 等 runner 参数
放在其后，不传 `--task`。输入格式、依赖文件内容、收集要求及脚本资源均参与请求身份计算。
helper 只封装当前计算，计算顺序由 Agent 决定，数值检查须结合 Gaussian Skill 作科学解释。

选择方法或准备已指定方法的执行时都使用本 Skill。从列出的路径读取具体方法 Skill。读取安装配置、检查方法可用性属于 Agent 的工作，尚未验证不应自动变成用户输入门槛。

科学 Conda 环境在执行机器上独立准备，再配置到主配置的 `execution.platforms.<platform>.bindings`，需要时由调度入口覆盖。生效绑定的 `python` 优先，否则继承平台/入口共享的 `python`。用 "$CORAGENT_PYTHON" 执行本地准备 helper；远程 runner 使用配置的 Conda prefix，不猜 python3、不用 --python 覆盖。PySCF / CF22D 使用 `bindings.pyscf.python`，不同时指定 Python command。缺失环境按[环境维护说明](../../../environments/README.zh-CN.md)处理，不在研究回合临时 pip install。


任务脚本与准备请求放在研究 Node 返回的 `work_dir` 下。
在 `--` 前传 `--output <work_dir>/<cell>.json` 保存完整请求。脚本输出
request_file/request_sha256，连同目标 `node_id` 交给 `job_start`，可选填 `timeout_seconds`；
不要手抄 command/inputs。相同输入与配置保留 work_id/request_id，主动重新计算才用
--work-id 指定新身份。修改请求文件后必须重新核对并计算摘要。

任务临时 Python 方法使用 `--script <文件.py> --backend <绑定>` 替代 executor/version，
通过 `--dependency <源>=<目标>` 暂存依赖、`--collect <相对输出>` 声明结果。
脚本和依赖会固定摘要并在所选 Python 绑定内执行。已登记输入用
`--input-artifact <id或引用>`；Runtime 核对其真实字节已暂存，并把来源关联到收集结果。

例如，RDKit 脚本使用当前绑定目标中已配置的 `structure` 后端：

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors \
  --config "$CORAGENT_JOB_CONFIG" \
  --script <work_dir>/analysis.py --backend structure \
  --collect analysis.json --output <work_dir>/analysis-request.json
```

脚本须相对 Job cwd 实际写出 `analysis.json`。把返回的 `request_file`、`request_sha256`
连同目标 `node_id` 交给 `job_start`。`--collect`/`outputs` 只声明收集要求，不创建文件或
重定向标准输出；`print()` 被保存到 `logs/stdout.log`，不会生成 `stdout.txt`。
选择本地平台只决定执行目标；直接执行 `bash -lc "python ..."` 不会解析 `structure`
绑定。使用其它科学库或远端执行时，选择相应已配置的 backend 与 environment。

所选调度器要求队列时配置 `submission.queue`；SSH 传输本身不要求队列，Qrun 不接受命名队列。
主配置中平台、调度入口或软件绑定的 `submission.resources` 保存 CPU、内存、walltime
默认值，绑定值覆盖生效入口的默认值。`allowed_queues` 不负责选择队列。可用
submission.queue_wait_seconds 设置一次性排队超时诊断事件；收到后查看
job_status.diagnostics。Q/R 尚无退出回执是正常现象；重投或改队列前先对账原 Job。

准备脚本在写入请求前，使用所选 runner 共用的纯 CLI 解析器校验透传参数；未知参数和覆盖受管输入/输出/可执行程序路径会被拒绝。xTB runner 固定为 GFN2-xTB，不要追加 --method。准备过程检查声明的参数和目标依赖；方法能否处理指定输入仍需通过实际科学 Job 验证。
