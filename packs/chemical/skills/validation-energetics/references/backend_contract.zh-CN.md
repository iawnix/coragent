# 科学 Job 合同

领域扩展负责科学输入、argv、解析与验证；`execution.json` 声明执行入口，Skill 说明选择条件和结果解释。

## 提交

`"$CORAGENT_PYTHON" -m research_agent.application.executors` 将扩展声明的执行入口与 Task 已绑定的平台、调度入口组合。软件配置位于主 `config.toml` 的 `execution.platforms.<platform>.bindings` 或该调度入口的 `bindings`；`CORAGENT_JOB_CONFIG` 指向生成的执行输入。准备器生成含 argv、`execution_target`、进程变量、固定输入和输出的请求。检查文件后，将返回的 request_file/request_sha256、node_id 和可选 timeout_seconds 交给 job_start。提交默认值在准备前配置到主配置。Runtime 把 prepared_ref、提交意图和 Job 一起登记；准备命令不写 Research Memory。

输入复制为带路径和摘要的快照，保持脚本 import 目录结构。Runtime 负责本地/远程进程控制；Skill 可以在 Job 内同步调用科学程序，不能自行后台化或另行提交调度任务。

## 环境

job_probe 只检查平台可达，不证明科学方法可用。command 和 activation_script 决定实际程序。CF22D 通过声明入口 `chemical.cf22d-doctor` 准备 Job，逐个选定环境检查依赖及方法构建。远程包装脚本的 Python 必须明确配置；缺依赖不回退系统 Python 或更换方法。

## 证据

job_start 返回 job_id；研究笔记引用真实 Job。job_collect 返回退出事实、output_validation，以及研究 Job 登记的 Artifact。退出 0、文件齐全、科学验证通过是不同事实；记录前读取 Skill result.json 和日志。复用已有 node_id，用 note 留存观察与下一步决策，或用 Result 发布可复用结论；同一发现不在两者或任务进展中重复抄写。一次计算不要求新 Node 或 Result。

通过 Skill 脚本或受管 Job 执行分析，用 `job_collect` 或 `artifact_register` 保存真实输出，再在 `research_update` 或 `research_result` 中引用已验证的 Artifact。科学输入/设置改变需新 Job；不确定提交用 job_reconcile 恢复，不能自动重提。

执行目录仅约束所选的已登记入口。通用 `job_start` 可以直接提交明确的 command、inputs、outputs，以及符合 Task 绑定的 `execution_target: {platform, scheduler_entry}`；临时 Python 方法也可使用准备器的 `--script` 与 `--backend`，无需新增目录条目。
