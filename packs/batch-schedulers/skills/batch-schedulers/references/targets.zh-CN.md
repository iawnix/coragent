# 平台与调度入口

平台选择、软件环境、存储和多平台计划统一见`execution-platforms`。

本机托管插件使用 `adapter = "batch-schedulers.<名称>"` 解析并固定版本。SSH 提交还要在远端部署脚本，显式配置远端 `handler` 参数数组。Qrun 等独立程序使用安装时返回的 `handler`。

例如，将以下 TRI 平台合并到安装配置中：

```toml
[execution]
schema_version = 2
default_platform = "compute"

[execution.platforms.compute]
transport = "local"
default_scheduler = "main"
storage.work_root = "/absolute/shared/coragent-jobs"
schedulers.main.executor = "tri"
schedulers.main.adapter = "batch-schedulers.tri"

[execution.platforms.compute.schedulers.main.handler_environment]
TRI_SOCKET = "/absolute/runtime/tri/server.sock"

[execution.platforms.compute.schedulers.main.submission.resources]
cpus = 4
memory_mb = 4096
```

在计算节点可见的存储上创建工作根目录。远程提交主机使用 `transport = "ssh"`
并设置 `ssh_host`；handler、socket 和工作根目录路径均属于该主机。
科学软件绑定单独配置在 `execution.platforms.compute.bindings` 下。
默认 `staged` 文件模式复制输入并收集输出；`storage.file_mode = "shared"`
要求工作区在所有参与主机上以相同路径可见。
