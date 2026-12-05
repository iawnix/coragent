# 平台与调度入口

平台选择、软件环境、存储和多平台计划统一见`execution-platforms`。

在所选平台的 `schedulers.<entry>` 下设置 `executor`、`handler` 和 `handler_environment`。
handler argv 使用提交端实际的 Python 与脚本路径。将示例中的
`/absolute/batch-schedulers-plugin` 替换为 `install.sh plugin list --json`
返回的已安装插件不可变版本 `path`，handler 位于该目录下的 `batch-schedulers/scripts/`。本机平台从已安装 Skill 的实际路径
定位脚本；SSH 平台则在远端提交主机安装独立 handler，配置远端绝对路径和 Python。
控制端的 `CORAGENT_PACKAGE_ROOT` 不代表远端路径。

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
schedulers.main.handler = ["/usr/bin/python3", "/absolute/batch-schedulers-plugin/batch-schedulers/scripts/tri.py"]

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
