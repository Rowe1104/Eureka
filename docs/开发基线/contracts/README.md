# 机器可读接口契约

| 文件 | 用途 | 公开版本 |
| --- | --- | --- |
| [openapi.yaml](openapi.yaml) | ARP/研究接口 OpenAPI 3.1 | 1.3.0（ARP 1.1；兼容新增只读路由） |
| [event-envelope.schema.json](event-envelope.schema.json) | DARE 领域事件信封 | 1.0 |
| [evp-plugin.schema.json](evp-plugin.schema.json) | EVP 插件清单与调用 | 1.0 |
| [research-profiles.schema.json](research-profiles.schema.json) | 观察包与确认计划 | 1.0 |

本次从既有 Markdown 的首个对应代码围栏原样提取，未更改协议字段。Markdown 原路径保留说明和链接。三个 JSON Schema 已通过基本 JSON 语法解析；OpenAPI YAML 完整解析、Schema 元验证、引用、正负例和兼容性尚未执行。见 [开发准入 C-01～08](../12-Codex开发准入与交接.md)。正式实现前将上述检查加入 CI，禁止维护两份独立权威定义。

## RC2 内核契约
- [事件信封 1.1](event-envelope-v1.1.schema.json) 与 [事件注册表](event-registry.json)：新写/旧读及扫描规则。
- [状态机](kernel-state-machines.json)：Task、ResearchPermit、Method、Publication 的命令与守卫。
- [方法及策略内部 Schema](method-strategy.schema.json)：候选、版本、验证、审批与策略试验记录，不是新公网接口。
- [检查入口](../../../tools/check_contracts.py)：完整 YAML/OpenAPI/JSON Schema 及引用/示例、注册表、状态机检查。使用 [依赖清单](../../../tools/requirements-contracts.txt)；实际运行日志以 CI 或本地命令为准。

本轮状态机已包含 Task、ResearchPermit、Method、Publication、Session、Action 六个聚合；事件注册表不重复使用旧创建/提交事件表达其他状态。运行检查：在有 Git 历史的仓库根目录，安装 tools/requirements-contracts.txt 后执行 `python tools/check_contracts.py`；兼容性基线锁定到 RC1 提取后的 commit 9096b6f25cf5e743c8a450d83bfc1f27f68e3bc7。CI 检查并非真实运行验收。
