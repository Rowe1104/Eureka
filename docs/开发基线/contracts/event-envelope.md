# DARE 领域事件信封 Schema

| 编号 | 状态 | 版本 |
| --- | --- | --- |
| ARP-E01 | 开发评审稿 · 设计提议 | 1.0 |

内核与订阅者以 event_id 去重。payload_ref 只指向该项目内不可变的已登记事件载荷，载荷读取另行鉴权。此信封不作为公网事件订阅授权。 调用语义见[系统接口设计](../04-系统接口设计.md)。完整 JSON Schema 见以下独立文件。

**机器可读权威文件：** [event-envelope.schema.json](event-envelope.schema.json)。

2.0-RC2 新写事件使用 [event-envelope-v1.1.schema.json](event-envelope-v1.1.schema.json)，历史 1.0 原样读取与保留；[event-registry.json](event-registry.json) 定义触发及订阅。迁移不改历史事件、不得双写副作用。
