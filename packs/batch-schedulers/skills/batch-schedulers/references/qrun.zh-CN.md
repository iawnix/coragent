# Qrun 调度入口

使用 `executor="qrun"` 和安装器提供的 `handler`，通过 `job_probe` 检查队列。提交时使用正数 CPU 与内存，省略命名队列和 `select`。任务通过 `job_start` 提交，使用工作区 Job ID 查询与收集。

资源池部署、调度策略和原生命令见独立插件的 `qrun/qrun` Skill。
