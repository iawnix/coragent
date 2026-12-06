# Minimal independent plugins / 最小独立插件

这些示例只在源码仓库中提供，不随 Core 安装或自动启用。示例没有 Core
Python 导入，也不包含 Pi 副本。修改文件后运行 `python3 -B tools/update_resources.py`
更新资源摘要，再独立打包、安装：

```sh
./install.sh plugin pack examples/plugins/tools --output /absolute/example-tools.tar.gz
./install.sh plugin install /absolute/example-tools.tar.gz --install-root /absolute/coragent
./install.sh plugin install examples/plugins/guide --install-root /absolute/coragent
```

| 目录 | 展示的契约 | 运行方式 |
| --- | --- | --- |
| `guide` | 标准 `SKILL.md`，无需 manifest | 安装后新会话加载 |
| `tools` | stdin/stdout Tool、Pi Durable 工厂、stdio MCP | 安装后新会话加载；需要 PATH 中有 Node |
| `adapter` | `coragent-external-job/1` 的调度器适配入口 | 配置 `adapter = "example.adapter.queue"` |
| `resource` | 有所有权记录的 plan/apply/update/inspect/reconcile/destroy | 使用下方 resource 命令 |
| `research-loop` | Core API 研究闭环、真实 Job、数值验收与中断恢复 | 安装后在新研究会话运行；需要本地计算平台 |

[`research-loop`](research-loop/README.md) 用一个低成本中点积分实验串起 Task、Research、Job、Artifact 和完成验收。
恢复测试在提交作业后、收集结果后强制终止 Worker，验证重启后复用原作业与材料。

`adapter` 是**尚未连接调度器的模板**：probe 返回 unavailable，提交返回
not_submitted，不创建任务。把实际调度器的 probe/submit/status/cancel/logs/collect
调用放入适配器；持久 Job、Task 和 Research 仍由 Core 管理。完整实现参考
`packs/batch-schedulers` 和 `packs/qrun`，不要在插件中另建一套 Job 状态机。

`resource` 只管理一个 JSON 标记文件。创建 spec 文件
`{"path":"/absolute/existing-directory/example-marker.json"}` 后：

```sh
./install.sh plugin install examples/plugins/resource --install-root /absolute/coragent
./install.sh resource plan demo --provider example.resource.marker --spec /absolute/spec.json --install-root /absolute/coragent
./install.sh resource apply demo --provider example.resource.marker --spec /absolute/spec.json --install-root /absolute/coragent
./install.sh resource update demo --spec /absolute/spec.json --install-root /absolute/coragent
./install.sh resource inspect demo --install-root /absolute/coragent
./install.sh resource reconcile demo --install-root /absolute/coragent
./install.sh resource destroy demo --install-root /absolute/coragent
```

plan 不创建文件；reconcile 只观察；destroy 校验 owner 与首次创建 operation
后删除自己的文件。未知结果先 reconcile，不盲目重试 apply。
这个模板没有实现远端资源、并发协调或生产级崩溃事务。

`tools` 中的 MCP 服务是标准库实现的确定性演示；生产服务应使用 MCP SDK。
Durable 工厂通过 `host.pi` 使用 Host 提供的 API，通过 `dispose` 释放资源。
`tools/extension.mjs` 的 `research` 工具演示 `api.coragent.core`：读取工作区身份、研究记录与当前任务，
不导入 Core 内部模块。完整契约见 [Core 服务 API](../../docs/PLUGIN_CORE_API.zh-CN.md)。
工具元数据声明 effect；read 可安全重放，external_write 不自动重放。
配置和凭据应进入私有配置区，不写入插件代码、Skill 或工具描述。

These source-only examples demonstrate independently installable skills, tools,
MCP, Durable extensions, scheduler adapter declarations and owned resources.
The adapter deliberately reports unavailable until connected to a real scheduler.
Run `tools/update_resources.py` after edits, then pack/install the chosen directory;
Core does not bundle these examples. See [the extension contract](../../docs/EXTENSIONS.md).
