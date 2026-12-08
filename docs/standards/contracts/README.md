# Eureka 正式开发机器契约

系统设计版本为 Eureka 2.0；以下是首个正式开发协议版本。未发布草案无需兼容，Git 保存历史。字段与结构以本目录机器文件为唯一权威。

| 文件 | 用途 | 版本 |
| --- | --- | --- |
| [openapi.yaml](openapi.yaml) | 公共 ARP/研究接口（OpenAPI 3.1） | 1.0.0 / ARP 1.0 |
| [event-envelope.schema.json](event-envelope.schema.json) | 唯一 DARE 事件信封 | 1.0 |
| [event-registry.json](event-registry.json) | 事件类型、订阅与扫描 | 1.0 |
| [kernel-state-machines.json](kernel-state-machines.json) | 核心聚合状态及守卫 | 1.0 |
| [evp-plugin.schema.json](evp-plugin.schema.json) | EVP 插件清单及调用 | 1.0 |
| [research-profiles.schema.json](research-profiles.schema.json) | 观察包与确认计划 | 1.0 |
| [method-strategy.schema.json](method-strategy.schema.json) | 内部方法及策略生命周期 | 1.0 |

任务列表/详情包含 Task.resources；资源授权和提案使用逐单位 ResourceCap，预算按独立账户分页查询，operations 为运行投影。事件只使用一种信封，不实现旧草案转换、双写或兼容路由。未知版本、字段、非法状态按规则拒绝或隔离；将来实际发布后才按 ADR 决定兼容策略。真实科研方法、冻结、数据、证据及历史事件仍须保留版本。

检查：在仓库根目录安装 `tools/requirements-contracts.txt` 后执行 `python tools/check_contracts.py`。不再依赖 Git 历史草案做结构兼容比较。实际 CI 日志仅证明静态契约；运行、安全及科学验收另行执行。

Session/Action 的组合恢复以 kernel-state-machines.json 的 cross_aggregate_rules 与 [DET-06](../03-系统详细设计.md#det-06) 为准；同一动作身份不可改绑，宿主受控恢复与普通传输重放分离。静态检查覆盖组合契约的结构与所需边，实际故障与账本行为由 DEV-014/027 验证。

普通订阅时间窗口的私有批准输入见 [subscription-window.schema.json](subscription-window.schema.json)。宿主还须验证释放事件、独立摘要、部署候选、项目及当前 grant；issued_at 至 not_after 的窗口不得超过 window_seconds（最多 1800），已登记运行不得展期。此契约不改变 ARP 公共协议或历史冻结研究。
