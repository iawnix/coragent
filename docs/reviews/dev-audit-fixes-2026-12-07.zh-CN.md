# dev 审查修复对照表

基于 `96df0bc9` 修复[审查报告](dev-audit-2026-12-07.zh-CN.md)的 R01–R19。保留合法域检查、资源保护和副作用不确定性；删除的是隐式方法替换、重复公共接口和无法覆盖的科学预算政策。

| 发现 | 修复及行为验收 |
| --- | --- |
| R01 插件整体超时 | stdin/stdout 非阻塞读写与等待使用同一 deadline；不读输入、填满输出及超时回收测试；未知副作用只允许 reconcile。 |
| R02、R18 卸载 | 共享 InstallationMaintenance 状态，preparing 阻止新启动；停止/枚举服务失败中止删除；真实启动检查与受控卸载边界测试。独立维护包补齐 secrets 模块。 |
| R03 发布门禁 | Release 依赖确定性 CI；对准备发布的同一 archive 执行安装、外部 cwd、真实 Worker、插件恢复、任务续跑及卸载验收后发布。CI 按 suite 清单准备 Host 和离线 wrapper 依赖。 |
| R04 大历史 | 保持 16 MiB 单帧限制，大响应/通知有序分块并服从背压；验证单个超大 Unicode entry、真实 Host attach/reconnect 与增量游标；print 使用消息分页。 |
| R05 双会话协议 | Host/4 统一 attach/read/create/resume 的 view_frame 和 session/event，使用同一 epoch/sequence；删除 session/view 和 view_stream 分支，旧请求显式拒绝。 |
| R06 科学判断 | ts_diagnostics 仅报告频率和几何观察，驻点与连接关系为 not_assessed；相同几何的能量差不再建立端点差异。正式 validation 仍决定科学验收。 |
| R07 IRC 方法 | strict、endpoint_relaxation、mode_displacement 显式选择；默认要求完整双向 IRC，失败不自动改方法；逐分支保留证据。 |
| R08 科学预算 | xTB/Gaussian/CF22D 保留正值/有限值等有效域；去掉任意上限，默认评估全部去重输入，显式预算记录 deferred/coverage；并发按分配 CPU 计算。显式程序内存可使用全部已分配内存，默认预留仍有记录。 |
| R09 输入分类 | 路径和多行正文作为消息；单行 slash 命令有独立分类；完整 TUI 输入分发测试。 |
| R10 Escape | 无面板拦截时取消命令等待并发送 durable pause；压缩轮询期间也遵守该规则。 |
| R11 失败草稿 | facet 抛出错误，由统一命令 owner 提示和恢复草稿；保持迟到响应保护。 |
| R12 分页 | 面板接入 Pi overlay 焦点，实际键盘分发可到达文档/选择器；增加文档鼠标滚轮。 |
| R13 布局 | 消费 panel/page/auto 模式，紧凑面板保留聊天；真实 VirtualTerminal 检查屏幕和选择结果。 |
| R14 清理 | doctor 汇总所有失去 owner 的运行记录，清理失败返回非零，不能用健康依赖掩盖失败。 |
| R15 私有日志 | prepare 异常只输出白名单错误类别/退出码/命令名，不读取日志片段；假秘密回归测试。 |
| R16 目录 | 临时文件、工具别名归入运行器托管区；旧目录只通过 GC 的年龄/活跃 owner/KEEP 规则处理。 |
| R17 Kitty 事件 | release 不触发动作；Ctrl+C/O/L、F2、Escape 的动作 repeat 按规则过滤，真实 CSI-u 测试。 |
| R19 安装菜单 | 菜单仅选择 job_config，环境准备走独立 compute prepare；使用真实 parser 遍历菜单，不重新补回退休属性。 |

## 测试工程

- 科学测试保留真实 CF22D orchestration，仅替代引擎原语，断言 thermo 调用、温度、压力和 TS 模式处理；构象预算验收实际 CLI 输出。
- 删除字符串自证与源码子串混合测试；wheel 内容通过实际构建检查；明确 execution_target_fixture 依赖，避免所有测试隐式建环境。
- 更新真实 Worker 假模型以读取唯一 job_collect 展示合同的 path 字段；provider quota 测试要求调用方显式选择 resource_unavailable，不重新加入自动改写。
- 后端恢复测试允许真实控制器的 30 秒轮询完成两个周期；不通过重新跑失败计算或跳过断言取得通过。
- 移除无法运行的历史 live scenarios 和 manifest 项。安装测试仍使用离线依赖和确定性模型；没有把远程测试伪装成本地验收。

## 验证范围和迁移

最终验证入口为 `tools/test/runner.py verify` 和 `release --artifact <archive>`；具体结果记录于 PR 的安全汇总，不附本机日志、数据库或测试目录内容。

Host/4 是不兼容更新：客户端需更新握手、分块解码和会话事件模型，不提供 Host/3 兼容别名。Phone 源码不在此修复范围，未宣称已通过 Phone 互操作验收。TUI 使用固定 Pi 的真实组件、VirtualTerminal 和既有命令/键盘回归测试，未做全部物理终端、图像协议或 SSH 组合的人工认证。

科学验证使用解析器、确定性引擎夹具和解析模型不变量；未运行生产 Gaussian/xTB、真实远程模型或远程集群，不据此宣称特定研究体系的化学准确性。
