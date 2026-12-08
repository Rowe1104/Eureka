# 现行工程、科学与安全规范

本目录保存既有 ADR、FR/AR/TC、详细设计、DARE 不变量和机读契约。它们是硬约束和技术参考，不再作为 Eureka 1.0 的日常实施路线入口。

- 当前产品/开发入口：[docs/current/README.md](../current/README.md)
- 当前技术实现：[docs/current/TECHNICAL-DESIGN.md](../current/TECHNICAL-DESIGN.md)
- Codex 执行说明：[docs/current/CODEX-HANDOFF.md](../current/CODEX-HANDOFF.md)
- 归档索引：[docs/archive/README.md](../archive/README.md)

| 规范 | 适用内容 |
|---|---|
| 00 项目纲领与 ADR | 目标、架构与责任边界 |
| 01 产品需求 | 历史 FR/AR；与当前 Eureka 1.0 需求冲突时，以当前需求为产品目标，但硬性安全/契约约束仍有效 |
| 03/04 详细设计与接口 | 领域事务、状态、ARP、材料、科研和治理 |
| 06/07 测试与部署 | 原测试、部署、安全和恢复约束 |
| 09/10/11 需求、决策和架构边界 | 历史需求映射、科研决策、扩展边界 |
| 13 DARE | 事务、事件、恢复和锁序 |
| 14/15/16 项目决策、DEV 依赖和研发规范 | 已批准决策、正式关口及开发规则 |
| 18/19/20/21 不变量、时序、FMEA 和 MVP 验收 | 必须保持的安全/科学约束 |
| contracts/ | 唯一 OpenAPI、Schema、事件、状态机、ARP/EVP 契约 |

原始 WP-00～WP-04 验收、冻结科研协议、证据与历史记录均保留。已合并、工程验收、真实模型运行、正式科学判断和授权批准是不同状态；不得混为一谈。
