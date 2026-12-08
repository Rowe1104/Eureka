# Eureka 1.0 技术实现说明

本文是 Codex 的实现依据，不要求新建同名服务或类。开工时先核对当前源码；若现有实现已满足要求，不重复开发。

## 1. 总体原则

继续采用当前模块化单体和确定性控制内核。复用：
- DARE：权威状态、授权、预算、事务、事件、任务、租约、恢复和审计；
- Research Foundation：Program、ResearchUnit、ContextManifest、MechanismHypothesis、HypothesisReview、ExperimentPlan、EvidenceProfile、ResearchManifest、ResearchFinding 等版本化研究对象；
- Discovery/Proposer：现有 ResearchProposer 端口、hypothesis_engine.py、discovery_host.py；
- Decision Service / Decision Pool：候选排序、许可、预算约束和结果驱动的方向选择；
- Executor / ARP：获准实验方法和外部执行；
- EVP：分析、科学验证插件及独立回执；
- Worker / Recovery：事件驱动推进、持久化等待、重试、恢复；
- Studio：现有授权读模型和研究过程可视化。

**禁止为了表达上述职责而增加微服务、数据库、消息队列、独立调度器或新的 Agent 类型。** 只有端到端证据证明缺口时，才做最小必要扩展。

## 2. 现有代码入口（开工时复核）

| 责任 | 现有入口 | 实施要求 |
|---|---|---|
| 提案抽象 | src/eureka/proposer.py | 复用 ResearchProposer，不建平行接口 |
| 当前发现 | hypothesis_engine.py、hypothesis_review.py、discovery_host.py | 保留 ContrastProposer 作为确定性基线，增加真实模型提案接入 |
| 研究对象/来源 | dare/research_foundation.py、postgres_research_foundation.py、foundation_refs.py | 复用 schema、版本、来源闭包和授权读取 |
| 研究选择 | dare/postgres_decision_pool.py、postgres_decisions.py、domain/decision.py | 复用决策快照、排序、许可和预算 |
| 执行与方法 | executors.py、research_sdk/、dare/postgres_execution.py、arp_client.py | 只执行获准方法；未知方法结构化等待 |
| 多轮研究 | private_study.py、bounded_host.py、sort_study.py、private_bounded.py | 复用状态机，将固定双轮扩展为受控结果驱动循环 |
| Worker/恢复 | worker.py、dare/postgres_events.py、recovery.py | 复用事件消费者、租约、重放和等待 |
| 验证 | research_sdk/evp.py、analyzer_v1.py、现有 verifier/confirmation | 生成和验证隔离，隐藏真值不进入模型上下文 |
| 工作台 | apps/web、现有 Studio workspace/read models | 只补闭环必需展示 |

## 3. 最小端到端数据流

```text
High-level Mission + Scope + Resource/Authority Envelope
                         |
                         v
             Authorized Research Context
      (knowledge, sources, observations, history, methods)
                         |
                         v
       Research Proposer / Model Adapter (untrusted)
       - discover candidate questions
       - produce competing hypotheses
       - propose discriminating predictions
                         |
                         v
       Schema / Provenance / Novelty / Feasibility Checks
                         |
                         v
       Independent Challenge / Hypothesis Review
                         |
                         v
       Existing Decision Service / Decision Pool
                         |
                         v
       Experiment Plan -> Freeze -> DARE Permit
                         |
                         v
       Existing Executor / ARP / Sandbox
                         |
                         v
       Versioned Results + Usage/Execution Receipts
                         |
                         v
       EVP / Independent Verification
                         |
                         v
       Research Foundation: findings, claims, knowledge,
       counterexamples, limitations, exact source versions
                         |
                         v
       New event -> decision re-evaluation -> next cycle
```

LLM 调用、网络请求、对象上传和实验执行不得持有数据库事务锁。外部效果未知时按现有 UNKNOWN/receipt 机制对账，不盲目重发。

## 4. 真实模型提案接入

复用 ResearchProposer。适配器只接收授权上下文：高层 mission、scope、排除项、精确版本来源/知识/观测/历史、已批准方法与执行器、资源边界。不得接收隐藏真值、评分键、未授权材料、跨项目数据、密钥或权限票据。

结构化候选至少包含：
- question、why_now、source_refs、novelty_or_gap；
- hypotheses[]，每个含 predictions、falsifiers、scope、uncertainty；
- discriminating_conditions；
- proposed_experiment（目标、干预、对照、测量）；
- required_method、resource_estimate、stop_conditions、next_action。

流程：
1. 读取并冻结授权上下文版本/摘要；
2. 在事务外调用模型；
3. 保存模型/版本、响应摘要、request ID、实际用量和时间；
4. 做 schema、来源、授权、重复、可识别性、成本与安全校验；
5. 通过现有 DARE 命令登记提案/假设/审查版本；
6. Decision Service 重新检查当前版本、预算和授权后决定是否许可。

结构校验通过不代表科学有效。模型不能直接写权威表、发许可、改变预算、解封样本或修改判据。

## 5. 研究方向选择

研究提案器提出候选；现有 Decision Service 在硬约束内选择。比较新颖性/未覆盖程度、证据缺口、实验区分力、预期信息价值、方法/数据/执行器可用性、资源成本、时限、风险和重复情况。

LLM 自评置信度不得作为证据强度或权限依据。保留多个候选、选择理由、未选原因、候选快照和策略版本。允许新证据触发重评。

## 6. 实验规划、执行和验证

- 研究提案器提出计划；可信层检查方法、工具、输入、资源、干预、对照、测量、分析和停止条件。
- 只允许执行已登记/批准的方法和工具。新方法沿现有 method proposal/trial/approval 生命周期；无获准方法时等待，不自动执行任意生成代码。
- 执行前冻结代码、环境、参数、数据/样本版本、分析器和判据。
- 执行器返回实际结果和回执；不得用模型编造测量数据填充缺失。
- EVP/独立审查使用生成阶段不可见的输入/角色/真值。
- 失败、缺失、零效应、反例和未定结果必须保留。

## 7. 长期循环与状态

复用现有事件、workflow、Decision Service、Worker 和 Recovery。逻辑循环：

MISSION → DISCOVER → REVIEW → SELECT → PLAN → AUTHORIZE → EXECUTE → VERIFY → UPDATE_KNOWLEDGE → RESELECT

每轮持久化 mission/scope revision、输入上下文和来源、候选问题/假设/审查、决策快照、实验计划/Manifest/许可/Run、原始结果/用量/验证回执、知识更新、下一步决策和人工干预。

可继续、转向、暂停、等待、终止或恢复。无可执行候选时持久等待，不空转、不无限派生；每轮设置预算、时限、候选数和派生深度硬上限。

## 8. Studio 最少展示

复用现有 Studio，展示使命与权限边界、候选问题及来源、假设和竞争预测、选择理由/未选原因、实验计划和冻结版本、执行状态/结果、独立验证、知识更新、下一轮决策、费用/用量/等待/人工干预。标记 synthetic/real、pilot/holdout、known/unknown。禁止静态数据或假按钮冒充真实后端状态。

## 9. 安全与授权

默认真实模型预算为 0。真实模型端到端验证前，须有明确授权绑定模型/账号/客户端、计费覆盖、资源规则、资料和网络范围、工具/沙箱范围、候选 SHA、目标、期限和停止条件。Item 136 e1714 批准的本地普通订阅采用独立运行窗口：首次启动冻结绝对截止，排队、所有提交、重试、实验和恢复均计入最长 1800 秒，无固定轮数或提交次数。到期禁发并终止本地子进程，已有回执可原键对账；未知后台停止、请求数和计量均保留 UNKNOWN。token 由供应商回执后计，增费通道禁用。其他计费模式仍按各自预授权硬上限。不得自动购买、升级套餐或切换未批准账号。费用未知、账号变化、回执未知、权限撤回时停止新派发并按原键对账。

正式留出集的生成、保管、评分、启封和盲评由独立角色管理；隐藏真值不交给生成模型。

## 10. 实施阶段（最多三个）

### 阶段 A：自主发现与研究选择
打通真实模型提案器和现有 Discovery/Decision Service。只给高层使命与授权材料，系统提出多个具体问题、竞争假设和不同预测，并自主选出值得研究的问题。保留 ContrastProposer 作为 B0 baseline。

出口：受控发现基准通过；真实模型调用有可信回执；没有逐项人工选题。

### 阶段 B：自主实验与独立验证
将系统选择的问题转为实验计划，复用批准方法、冻结 Manifest、DARE 许可、Executor/ARP 和 EVP。依据真实结果更新知识并决定继续/转向/等待/终止。

出口：至少一条端到端真实模型驱动路径，含实验执行、独立验证和结果驱动下一步。

### 阶段 C：持续闭环与最终基准
复用 Event/Worker/Recovery/Decision Service 连接下一轮，连续运行多个研究周期，完成 ACCEPTANCE.md 的隐藏场景和基线对照，给出明确 Go/No-Go。

不要把三个阶段拆成大量微型工作包。优先一次纵向打通；默认一个集成 PR，确有依赖需要时最多两个阶段性 PR。
