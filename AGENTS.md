# Eureka — Agent 开发规则

## 当前项目目标与文档权威

Eureka 1.0 的唯一当前产品/开发入口为 [docs/current/README.md](docs/current/README.md)。开始工作前必须阅读：
- [当前状态](docs/current/STATUS.md)
- [产品需求](docs/current/REQUIREMENTS.md)
- [技术实现说明](docs/current/TECHNICAL-DESIGN.md)
- [验收基准](docs/current/ACCEPTANCE.md)
- [Codex 交接指令](docs/current/CODEX-HANDOFF.md)

人类提供最高层研究使命/领域、范围、资源和权限边界；Eureka 自主发现具体问题、选择方向、形成竞争假设、设计/执行实验、独立验证、更新知识并决定下一步。不得要求人类逐项提供具体科学问题、假设或实验顺序。

## 既有硬约束继续有效

- DARE 是权限、预算、事务、任务、状态、证据和恢复的确定性权威内核。模型/Agent 只提交提案和回执，不直接写权威状态。
- 复用现有 ARP、EVP、Research Foundation、Decision Service/Decision Pool、Executor、Worker/Recovery 和 Studio。
- 继续遵守 docs/standards/contracts/ 中的机器契约，以及已批准 ADR、DARE 不变量、权限、预算、恢复和科学验证约束。
- 默认真实模型预算为 0。未经明确授权不得产生外部/付费模型调用、上传私有材料、使用未批准账号、访问生产、公开发布或解封正式留出样本。
- 保留历史研究版本、冻结协议、原始数据、失败记录和审计证据。不得将合成/受限工程验收称为真实科学发现。

## 开发策略

- 当前只以 Eureka 1.0 最小自主科研闭环为目标；三个大阶段见 docs/current/CODEX-HANDOFF.md。
- 不增加微服务、数据库、消息队列、独立调度器或新的 Agent 类型，除非端到端证据证明无法复用现有系统且负责人批准。
- 不重复开发 WP-00～WP-04 已有且验收的工程基础。先检查当前 main 源码和测试，再做最小纵向改造。
- 不把开发拆成大量 DEV/PR。优先一次端到端实现，默认一个集成 PR，必要时最多两个阶段性 PR。
- 普通、可逆的实现细节由 Agent 自主决定，不逐项询问用户。只有涉及新增费用/模型账号、外网或私有材料传输、真实参与者、正式留出、公开/生产访问、硬约束/契约变更或无法安全实现时，才暂停受影响部分并报告。
- 实际运行适用测试，记录命令、SHA 和 PASS/FAIL/NOT RUN；保留首败和重跑。不得通过删测试、降断言或修改判据换取通过。
- 不得自行合并 main、修改分支保护/Secrets/必需 CI、部署公网或正式发布科研成果。

## 历史文档状态

旧的 01/02/03/05 文档已归档为历史快照，原路径保留兼容入口；新开发以 docs/current 为准。历史 WP 验收和冻结科研协议保留原文。归档索引见 docs/archive/README.md。
