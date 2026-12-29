# Slurm 接入

配置 `executor="slurm"`，本机使用 `adapter="batch-schedulers.slurm"`。SSH 还需配置远端 `handler=["/usr/bin/python3", "/absolute/batch-schedulers-plugin/scripts/batch.py", "slurm"]`。通过 `CORAGENT_SBATCH`、`CORAGENT_SQUEUE`、`CORAGENT_SACCT`、`CORAGENT_SCANCEL` 配置原生命令路径。

`submission.queue` 选择 partition。CPU、内存、GPU 分别转换为 `--cpus-per-task`、`--mem`、`--gpus`；可选站点参数 `account`、`qos`、`constraint`、`gres`（与 `resources.gpus` 互斥）及安装级 `extra_args` 映射为 `--account`、`--qos`、`--constraint`、`--gres` 与受保护附加参数。可通过 `job_logs` 读取 `stdout`/`stderr`/`scheduler_stdout`/`scheduler_stderr`。用 `squeue` 观察当前状态和等待原因，用 `sacct` 查询终态记账。设置 `AccountingStoreFlags=job_comment` 保留提交注释，恢复通过注释匹配完整请求身份。`COMPLETING` 仍处于清理过程，退出信号计入归一化退出码。

连接方式、存储和提交日志见[目标配置与恢复](targets.zh-CN.md)；查询、日志和取消检查见[原生命令](commands.zh-CN.md)。
