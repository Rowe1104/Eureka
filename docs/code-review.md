# Eureka 项目代码审查指南

Eureka 使用 GitHub PR 上的 **Codex Review** 做首次代码审查和修订后的复审。本机用于开发、调试和运行真实环境验收。协调方核对最终提交、审查意见、测试证据及合并授权。科研结论的独立确认和仓库要求的人工批准各有自己的证据。

## 从请求到完成

1. **确认审什么。** 在 PR 写明 DEV 或获批变更、目标分支、当前 head SHA，以及此次改动对应的契约或验收条件。把复现步骤和可共享的日志放在 PR 可访问的位置。若多个 PR 同时修改迁移、认领事务或公共契约，复核与最新目标分支组合后的行为。
2. **在 Draft 显式请求。** 本轮提交、前置依赖集中同步与定向检查完成后，在 Draft 评论 `@codex review`，记录请求链接与业务 head。同一 head 已有本轮 Draft 显式请求时跟踪原请求。核实 Codex 已启动；项目流程不以推送、转 Ready 或集成的自动审查代替显式请求。仓库根目录的 [Code Review Rules](../AGENTS.md#code-review-rules) 给出长期规则。
3. **核实回执。** 在 PR 的 Codex 审查或机器人维护的摘要中，核对机器人身份、Code review 完成状态和受审提交。Codex 明确报告当前提交无发现，也算完成。记录 head SHA 和回执链接；摘要可能随复审更新。仅有请求、👀、旧 SHA、运行中、失败或额度提示时，状态为待审或受阻。CI 成功和“零条评论”都不足以证明审查完成。
4. **处理和复审。** 保持 Draft，在原线程说明修复位置与验证结果，或给出可核实的反证，核实后解决线程。推送业务修订后显式请求新 head 复审，记录新回执。若连接、权限或额度阻塞，登记原因和恢复条件，恢复后继续 GitHub 审查。
5. **决定能否合并。** 在合并前重新读取 PR head、适用 CI、未解决线程、真实环境验收和所需批准。把最终 SHA、Codex 回执、适用检查和未测范围记入验收记录。负责人或已获授权的协调方在仓库保护与授权范围内执行合并。[研发规范 §8](standards/16-研发与Agent开发规范.md)

## 随改动选择验证场景

最终业务 head 的 Draft 显式云审完成且线程全解后，将同一候选转 Ready，自动启动全部适用正式 CI。核收时依次记录 Draft 请求、完成回执、线程核查、Ready 事件、PR head、目标 base、Actions 验证的 merge SHA 和 run/attempt。工作包或验证计划要求完整三阶段 Compose 时，核对每个阶段的实际日志。返修先读首败日志，同轮按逻辑分别提交，定向复验后一次推送。

### 合并前的两种云审情形

- 前一提交云审已完成且线程全解，新提交仅同步 `origin/main` 时，协调方核实相对主干的业务差异与已审版本一致，与期间合入文件无语义冲突，并记录两版 SHA、已审回执及对比证据。新候选必选 CI 全绿且适用验收通过后，可按原授权免等二次云审。
- 必选 CI 已全绿、审查线程均已解决且云审持续 Running 满 20 分钟时，用一次定时唤醒在 Item 请主人决定是否免等合并，记录决定。该例外仅处理合并等待，不能据此提前转 Ready。

### 风险场景

| 改动路径 | 问题怎样触发 | 用什么证据判断 |
| --- | --- | --- |
| DARE 命令、权限、租约 | 项目 A 的主体引用项目 B 的材料；旧持有者在租约回收后继续写 | 读取与写入均按项目、当前权限和代次裁决。检查拒绝后权威状态与业务副作用。[授权](../tests/integration/test_authority.py) · [租约回收](../tests/integration/test_lease_recovery.py) |
| 认领、预算、事件 | 两个连接竞争同一任务；成功提交后回执丢失；重复或乱序投递 | 用真实 PostgreSQL 检查唯一有效租约、费用分录、回执及 Outbox。回放投影不应再次产生业务效果。[认领](../tests/integration/test_execution.py) · [预算](../tests/integration/test_budget.py) · [事件](../tests/integration/test_events.py) |
| Alembic 和持久化 | 两条迁移分别在空库通过；已有部署仅应用其中一支 | 检查合并候选的迁移图。在空库及各受影响的已部署起点升级，对比最终 head、约束和代表性历史行。涉及有意拒绝降级的迁移，核对拒绝后数据及受支持的回退路径。[迁移集成测试](../tests/integration/test_migration_heads.py) |
| 材料、模型执行器、科学判据 | 受限材料进入模型输入；离线模式触发外部调用；同一样本重算被计为独立确认 | 沿材料来源、版本、执行授权和结果写入逐段核对。冻结后的协议与数据可追溯；报告合成输入、离线执行与真实接入各自的验证范围。[材料](../tests/integration/test_materials.py) · [离线执行器](../tests/integration/test_offline_model.py) · [科研不变量](standards/18-系统架构不变量规范.md) |

从已有测试入手，检查断言是否会在上述故障出现时失败。新功能按对应 DEV 的 INV、SEQ、TC 和验收阶段补充场景。每项验证记录实际命令、环境及 PASS、FAIL 或 NOT RUN。需要数据库锁、迁移、持久化或 S3 证据时，按[开发环境指南](development.md)运行隔离验收，Compose 入口为 `bash tools/check_compose.sh`。

## 示例：迁移图能合流，数据仍可能有缺口

假设版本 A 建立列，版本 B 建立约束，已有部署可能仅处于 A 或 B。审查者应沿两条路径确认升级后两项都存在，并检查回填是否改写历史值。有效意见可以写为：“从已部署版本 B 升级时，这个条件会跳过回填；旧行保留空值，随后添加非空约束会中止部署。可用一条 B 版本历史行验证。” 只有演示空库升级的日志无法覆盖这个场景。

GitHub 集成的设置和触发方式见 [OpenAI Codex Review 文档](https://learn.chatgpt.com/docs/third-party/github)。

仓库的 Engineering quality 和主干 Contract validation 使用只读工作流，负责 CI。Codex GitHub 集成的自动审查设置独立于仓库 workflow；机器人摘要中的 Review trigger 可用于核对某次请求的实际来源。保留 Draft 评论链接及受审 SHA，单独记录后来发生的自动审查。

## 后续工作包审查

按 [工作包计划](03-无人值守开发计划.md) 核对 MUST、依赖及授权；检查科研假设/Manifest/证据与成果的精确版本、角色隔离、实际预算与冻结判据，严禁自证或假数据。每包整体核收实际 Studio 浏览器路径和候选 SHA；内部切片可按风险组织 PR，不要求每个小改动都交付界面。

## WP-00 CI 与门禁审查

WP-00 变更按 [专项规范](05-WP-00-CI与研发预览基础设施规范.md) 核查 L0～L4 适用范围、影响分类 fail-closed、同一 SHA、缺失/跳过 job、PostgreSQL 锁测量、首次失败诊断及 Preview/Research 隔离。不得以重跑偶然通过、隐藏 required check、扩大锁参数而不测量或跳过完整系统验收作为修复。分支保护/required checks/Secrets 变更必须单独批准。
验收时比对 Gate 工件中的三个 SHA、run/attempt 和 `passed`，再通过操作者 status 核对实际容器、候选与项目，通过 Studio 的授权入口及运行看板核对同一项目及实时投影。原始 SQL、访问码及凭据不进入工件。[运行和回退命令](development.md#在本机预览已验证的-pr)
