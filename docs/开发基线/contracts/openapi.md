# Eureka OpenAPI 接口契约

| 编号 | 状态 | 版本 |
| --- | --- | --- |
| ARP-OAS | 开发评审稿 · 设计提议 | 1.3.0 |

对应[系统接口设计](../04-系统接口设计.md)。独立 YAML 文件为完整 OpenAPI 3.1 文档，所有本地引用均在该文件内解析。operationId 为调用方及测试索引。对象存储 PUT 使用票据约束，主机名由受控存储配置提供。示例使用合成标识、时间与限额。

**机器可读权威文件：** [openapi.yaml](openapi.yaml)。

OpenAPI 1.3.0 为兼容扩展，新增 offer 与 budget-accounts 只读路由；旧 ARP 1.1 路由/Schema 不变。参见 ARP-13。
