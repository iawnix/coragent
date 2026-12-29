# Torque 接入

配置 `executor="torque"`，本机使用 `adapter="batch-schedulers.torque"`。SSH 还需配置远端 `handler=["/usr/bin/python3", "/absolute/batch-schedulers-plugin/scripts/batch.py", "torque"]`。原生命令为 `qsub`、`qstat`、`qdel`，通过 `CORAGENT_QSUB`、`CORAGENT_QSTAT`、`CORAGENT_QDEL` 覆盖路径。

CPU 请求转换为 `nodes=1:ppn=N`（若设置 `resources.gpus` 则追加 `:gpus=G`），内存为 `mem=Mmb`，`submission.account` 转为 `-A`，`submission.gres` 转为 `-l gres=...`（与 `resources.gpus` 互斥），安装级 `submission.extra_args` 在保留参数校验后追加。可通过 `job_logs` 查看运行中或已结束任务的 `stdout`/`stderr`/`scheduler_stdout`/`scheduler_stderr`。handler 读取 `qstat -x` XML，恢复范围取决于安装保留的记录，匹配 `CORAGENT_REQUEST_ID`。Maui/Moab 站点可用 `checkjob JOB_ID` 诊断资源可行性；记录消失仍为未知状态。

连接方式、存储和提交日志见[目标配置与恢复](targets.zh-CN.md)；查询、日志和取消检查见[原生命令](commands.zh-CN.md)。
