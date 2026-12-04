# 机器可读接口契约

| 文件 | 用途 | 公开版本 |
| --- | --- | --- |
| [openapi.yaml](openapi.yaml) | ARP/研究接口 OpenAPI 3.1 | 1.2.0（ARP 1.1） |
| [event-envelope.schema.json](event-envelope.schema.json) | DARE 领域事件信封 | 1.0 |
| [evp-plugin.schema.json](evp-plugin.schema.json) | EVP 插件清单与调用 | 1.0 |
| [research-profiles.schema.json](research-profiles.schema.json) | 观察包与确认计划 | 1.0 |

本次从既有 Markdown 的首个对应代码围栏原样提取，未更改协议字段。Markdown 原路径保留说明和链接。三个 JSON Schema 已通过基本 JSON 语法解析；OpenAPI YAML 完整解析、Schema 元验证、引用、正负例和兼容性尚未执行。见 [开发准入 C-01～08](../12-Codex开发准入与交接.md)。正式实现前将上述检查加入 CI，禁止维护两份独立权威定义。
