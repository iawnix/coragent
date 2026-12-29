# Phone 客户端协议

本文描述当前 CoRAgent 服务端合同。CoRHub 在独立仓库维护；这里不指定其版本号、
内部文件位置或发布状态。连接与配对见[CoRAgent Link](CORAGENT_LINK.zh-CN.md)。

## 协议身份

规范值来自 `packaging/coragent_packaging/manifests/identity.json`，由 `tools/layout.py` 同步到运行时代码：

| 项目 | 当前值 |
| --- | --- |
| Host initialize 请求和响应 | `coragent-host/4` |
| Link WebSocket 子协议、配对响应 protocol | `coragent-link.v1` |
| Phone 设备 token 前缀 | `cad_` |
| Host token 前缀 | `cah_`，仅 Host 使用 |

Host 和 Link 是两个传输层，版本号独立。客户端应使用当前 Host 协议，不回退到旧版本。
设备 token 由服务端签发；修改旧 token 的前缀不能转换身份。

## 配对和连接

- 配对兑换：`POST /v1/pairings/redeem`，字段为 `code`、`deviceName`。
- 响应包含 `relayUrl`、`protocol`、`hostId`、`deviceId`、`deviceName`、`deviceToken`。
- Link 路径：`/v1/link`；认证头：`Authorization: Bearer <device-token>`。
- 配对码有效期五分钟、只能使用一次。`hostId` 和 `deviceId` 是 UUID，设备绑定指定 Host。
- Host 消息是 UTF-8 NDJSON，通过 WebSocket 二进制帧传输。

初始化示例（实际发送为单行 JSON 加换行）：

```json
{
  "id": "phone-1",
  "method": "initialize",
  "params": {
    "protocol": "coragent-host/4",
    "server_id": "00000000-0000-4000-8000-000000000001",
    "client": { "name": "corhub" }
  }
}
```

客户端根据 initialize 返回的 capabilities 展示功能。`session/list` 返回的会话摘要包含
`online` 与 `hibernated` 状态（空闲或终态会话的 Worker 可能处于休眠，读写/发消息时透明唤醒）。
会话创建、恢复和 `model/select` 使用 `model: {provider, id}`。读取与附着的游标为
`after_cursor: {epoch, sequence}`；epoch 改变时重新读取快照。输入使用稳定
`request_id` 与 `client_message_id`，响应丢失后查询 `input/status`。
终端客户端附带 `presentation: "terminal"` 时，Host 响应额外保留本地 `client` 传输描述符；
其他客户端默认剥离该字段。

## Monitor 和材料

Monitor 方法、请求字段、分页和 DTO 以[Monitor 合同](../contracts/monitor/README.md)为准。
任务控制需要稳定 `request_id` 和当前 `expected_revision`；取消任务明确选择
`jobs: "keep"` 或 `jobs: "cancel"`。控制状态保存在 SessionWorker 的 Pi durable 中。

执行记录区分 `producer` 和 `reason`：来源为 `user`、`job_manager`、`task_controller`，
原因为 `user_message`、`job_event`、`task_continue`、`execution_retry`、
`final_response_retry` 或 `initial_submission_retry`。多工作区总览可使用
`monitor/overview-batch`（`coragent-monitor-batch/1`），由 Host 聚合且不唤醒休眠 Worker。
Task DTO 使用 `research_context`，其可用性、投影完整性及摘要状态
含义见[研究上下文](RESEARCH_CONTEXT.zh-CN.md)。

推荐显式 `monitor/subscribe` 并按 `monitor/change` 刷新。首次成功订阅会清空该连接全部旧式隐式订阅，未切换的客户端仍可接收 `monitor/event`。`session/event` 与 attach/read 共用
`cursor: {epoch, sequence}`，包含 `view_frame`；frame.sequence 与 cursor.sequence
相等，增量 base 指向上一帧。各客户端使用同一协议，不再提供独立终端事件通道。
重连重新取得快照并丢弃不属于当前 epoch 的事件。

单个 NDJSON 帧上限为 16 MiB。更大的响应/通知按顺序传输为
`{"chunk":{"id":"...","index":0,"bytes":123,"final":false,"data":"base64..."}}`。
每个逻辑消息的片段必须连续，index 从 0 递增，bytes 是完整 UTF-8 JSON 字节数。
解码后逐块累加字节，最后一块 final=true 时验证总长度并解析一次 JSON。
禁止提前按声明长度分配内存；顺序、长度或编码错误关闭连接。
客户端请求仍受 16 MiB 限制；大输入应使用领域分页/材料接口。
旧 Host 协议客户端需要更新握手、分块和会话合同。
`files/*` 提供目录、内容范围读取及材料固定能力，详见[文件合同](../contracts/files/README.md)。
这些查询不调用模型，也不会自动恢复用户暂停的任务。

## 客户端验收

握手、配对、撤销和消息合同可用本仓库的确定性 Host/Link 测试验证。
真实 Dart 客户端互操作使用 `tools/test/runner.py phone`，需要显式提供客户端源码、
本机私有测试目录下的 Flutter SDK 和缓存，参见[测试运行器](../tools/test/README.md)。
客户端联调和手机实机验收是不同范围，服务端测试通过不代表两者已经完成。
