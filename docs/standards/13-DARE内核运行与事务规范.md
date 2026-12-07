# DARE 内核运行与事务规范

> 现行硬约束继续有效；原初始状态、历史开工顺序和示例不代表当前待开发任务。当前能力见 [01](../01-当前能力.md)，后续唯一活动计划见 [WP-00～06](../03-无人值守开发计划.md)；当前仅待负责人授权 WP-00，WP-00 全部适用验收完成并经负责人确认后，才可另行授权 WP-01，科研扩展见 [02](../02-无人值守科研架构.md)。

| 版本 | 状态 | 适用范围 |
| --- | --- | --- |
| 2.0 | 正式开发设计；G0-A 及实现验证按阶段执行 | 科研控制、状态机、内核端口、事务、恢复及扩展 |

本规范补足 ARC-10、DET-01～14、[核心架构边界](11-核心架构边界与扩展规范.md) 和 [科研决策](10-自主科研决策规范.md)。现有科学证据和权限标准不降低。机器状态机与注册表是实现输入，数据内容与实验方法由后续协议定义。

## 1. 运行模型：有界自治而非无限对话

```mermaid
flowchart TD
  A["批准目标 / 来源 / 协议 / 预算"] --> B["持久观察窗口、缺口、结果、反例"]
  B --> C["事件触发有界提案作业"]
  C --> D["上下文权限过滤 / 研究智能提案"]
  D --> E["校验与方法解析"]
  E -->|没有匹配方法| F["方法候选 / 受控 pilot"]
  F -->|获准登记| E
  E -->|合法意图| G["候选池 / 决策快照 / 排序"]
  E -->|不合格| H["拒绝或暂缓 / 理由 / 重开条件"]
  G --> I["工作流修订 / 许可"]
  I --> J["合格执行器认领 / 预留 / 租约"]
  J --> K["原始成果与终止回执"]
  K --> L["独立验证 / 分析 / 主张修订"]
  L --> B
  H -->|有新来源或条件改变| B
  G -->|无预算或节点| H
```

**系统启动条件**：项目、目标、获准来源或合成环境、至少一个研究协议、初始方法原语、预算及治理策略均有确切版本。项目创建时登记工作流空修订、决策头、预算账户和初始扫描计划。系统没有研究 Agent 时仍可由确定性模板登记初始观察/澄清任务，但不得伪造复杂假设。没有合格执行器或授权额度时保留可恢复等待，不能保证持续产出。默认合成运行不使用真实厂商资源、外部数据或个人会话。

**四条独立循环**：

| 循环 | 触发/持久输入 | 输出/停止条件 |
| --- | --- | --- |
| 发现循环 | 目标、窗口到期、资料缺口、已登记观测、冲突 | 候选提案、重开/等待理由；同一源版本和语义动作最多一次 |
| 选择与执行循环 | 合法意图、能力/预算/策略变化、许可到期、任务终态 | 确定性排序、许可、认领、结果；无可行项结束本轮 |
| 证据循环 | 提交材料、受控验证/分析、独立确认 | 观察→分析→候选判断→审查；可支持、挑战、未定或撤回 |
| 元科研循环 | 策略评估计划、方法缺口、已达预设研究窗口 | 方法/策略候选及试验；受独立预算和批准约束，不自动改变宿主 |

任何循环都由已提交事实驱动，不依赖持续存在的 LLM 对话。等待不是失败。规则/Agent 的提案作业超时只影响该作业，已登记科学事实不回滚。模型建议按实际可获知模型版本、提示模板摘要、上下文清单、参数及原始输出留证；模型非确定性输出不强求逐字再生成。**可回放**指固定提案、快照、策略和结果输入后宿主状态/决定等价，而不是重调模型必然得到相同回答。

## 2. 研究领域对象与边界

| 对象/聚合 | 权威责任域 | 不变量 |
| --- | --- | --- |
| Project、Goal、PolicyVersion | 治理 | 目标与策略有版本，项目停止代次单调 |
| Proposal、CompiledIntent | 研究入口/应用 | 保存来源、预测、方法绑定、硬资源及去重键；提案本身无执行权 |
| Lead、LeadRevision、ClaimRelation | 科研状态/知识 | 主张历史追加；分支/综合引用确切版本且祖先无环 |
| Workflow、WorkflowRevision、NodeSpec、Dependency | 工作流 | 修订不可变、依赖无环、头 CAS；在途节点保持原绑定 |
| ResearchDecision、Candidate、Permit | 决策应用 | 每项目至多一条未消费许可；消费、游标、Run、预留同事务 |
| Task、Lease、Run | 执行控制 | 唯一活动租约，单调 generation、每尝试一个 Run、旧代不可提交 |
| Session、Action | 受控交互 | 每会话单一未决动作，固定 command_id、序号与世界版本 |
| MethodProposal、Version、Validation、Activation | 方法治理 | 试验与正式分开；审批、版本、撤销有来源；插件只能产生候选 |
| StrategyVersion、Trial、Activation | 策略治理 | 保留基线、留出评估、回滚；不能改变宿主硬约束 |
| Snapshot、Batch、Sample、Observation、Analysis | 科研协议/来源 | 冻结后生成确认样本；共享与独立单位登记；所有结果与终止进入口径 |
| EvidenceRevision、Review、Publication | 证据治理 | 不覆盖判断；批准精确版本；撤回与隐藏独立于更正 |
| BudgetAccount、Reservation、Ledger | 资源 | 独立计量单位，spent+held≤limit，UNKNOWN 属 held 子集 |
| Event、Outbox、Inbox、Receipt、Audit | 事务与基础设施 | 状态和事件同事务；至少一次投递、业务幂等；审计不可伪造 |
| Artifact、EntityVersion、SourceEdge、ContextManifest | 资料 | 确切版本、哈希与 ACL；历史来源与实际发放可追溯 |

内部实体 ID 用 UUID，接口可使用受控字符串 ID；两者映射显式验证，不将外部 ref 当作 SQL 或路径。所有项目外键使用 project_id 与 id 的复合约束，跨项目访问必须显式授权导入脱敏新工件，不直接连边。

## 3. 应用命令、事务与异步边界

命令由经过认证的主体/服务身份调用。统一 CommandContext 包含项目、主体、授权版本、相关 ID、幂等键、预期版本和触发事件引用。请求摘要规范化后登记 receipt；同键异输入拒绝，重复请求重新鉴权后返回原回执。失败原因、外部依赖和时限作为结构化状态或明确错误保存。数据库事务不包含 LLM 调用、网络请求、上传、Git 或沙箱执行。

| 命令组 | 原子写入 | 外部/异步后续 |
| --- | --- | --- |
| create_goal / mark_window_due | goal、空 workflow、覆盖格/扫描键、事件、审计 | 唤醒提案作业 |
| record_proposal / compile_intent | 提案、来源、方法匹配结果、签名、派生计数、事件 | 缺方法走方法候选；合法意图进入候选池 |
| commit_decision | 决策头 CAS、候选快照与拒因、任务/工作流修订（如必要）、旧许可关闭、新许可、事件 | 不增加 held；等待认领 |
| claim | 停止闸门、授权、头/许可/任务匹配，原子占配额、预留、lease、run、实际上下文清单、receipt、事件 | 执行器才获取授权输入；消耗许可并推进轮换 |
| heartbeat / start_run | 校验当前 fence/DB 时钟，更新到期或 RUNNING、事件（有实际版本变更时） | 不超过同意与任务硬时限 |
| submit / release / expire | 材料版本核验、关闭租约/Run 执行权、结算或保留 UNKNOWN、任务迁移、事件与回执 | 验证作业/有界重试，迟到写入拒绝 |
| register_action / reconcile / resume_after_reconcile / retry_same_command | 绑定原动作、会话、Run、代次及世界；未知同事务挂起并保留敞口；可信回执结算实际费用；恢复/重试按 DET-06 与跨聚合守卫原子提交 | 普通重传只查询；受控重试提交后才发出新的 attempt；撤权/终态只对账 |
| record_analysis / revise_lead | 精确输入/分母/分析版本、关系、主张修订、事件 | 提案/读模型更新；不自动发布 |
| activate_method / strategy | 独立验证、明确审批、状态、版本、范围及事件 | 只影响后续编译或选择；撤销封止在途后续动作 |
| freeze / review / publish / withdraw | 受控快照/审查/发布或撤回版本、可见性屏障、审计 | 按当前批准范围重建公开投影 |
| pause / revoke / stop / recover | 闸门/停止代次、拒绝记录、审计、事件 | 分批回收、停止执行器、检查恢复水位；不宣称远端已经停止 |

所有命令失败均遵守数据库全回滚；外部效果未知走对账而非假定回滚。对象先暂存且锁定版本、摘要，再写引用；未提交孤儿对象仅在不存在权威引用及暂存租约时按保留期清理。已发放上下文、许可、审批和动作回执必须引用确切输入版本。

## 4. 状态机与调度

[机器状态机](contracts/kernel-state-machines.json) 明确 Task、ResearchPermit、Method、Publication、Session、Action 的状态、守卫和对应事件。其余状态遵守下列规则：

- Lease：活动→关闭，关闭原因分别 completed/released/expired/revoked；过期是数据库时钟判定，不需要先等待扫描。关闭不可逆；重领 generation 加一。
- Run：已分配→执行中→执行权关闭→对账完成；任务验证在执行权关闭之后独立运行。UNKNOWN 使对账未完成，不延长执行权。一次 Run 的费用分录按 effect_key 唯一。
- Proposal：received→accepted/deferred/rejected；accepted 表示结构/研究准入而非任务已执行；获选/未选按每轮 decision_candidate 追加。deferred 的重评创建新决定，不覆盖旧结果。
- Workflow：active/paused/archived，归档不可变；可创建继承来源的新工作流。节点任务通过显式依赖边判据释放。
- Lead：candidate→investigating→continued/deferred/archived；deferred/archived 有新材料且满足重开规则才产生新修订。研究判断支持/挑战/未定与处置状态独立。
- Evidence：探索候选、确认分析、审查、发布是不同记录类型而非一个可由任务自动升级的字段。允许撤回无替代结论；受影响下游证据标待复核，公开视图不再显示已撤回结果。

现有研究策略按 4D+2G+U−C、三类轮换、单未认领许可实现。DecisionPolicy 接收显式快照（候选、版本、可用能力、预算、游标、已提交事实水位），输出排序和理由。快照计算在事务外；commit_decision 锁项目决策头、重查源版本/策略/资源状态。事件积压不得让旧许可失效逻辑失效，认领必重新检查。规则不得按模型置信分直接授予证据、预算或权限。

重试分类：USER_EXIT、NODE_OFFLINE、CAPABILITY_MISMATCH、TASK_DEFECT、TRANSIENT_FAILURE、TERMINAL_FAILURE、AUTH_REVOKED、UNKNOWN_EFFECT。历史 ARP Release.reason 为自由文本，只作为说明，可信平台根据回执、时钟及客观情况决定类别，不能由节点自行豁免计数。用户主动退出不作为科学失败或负面样本；节点离线冷却该节点、任务缺陷暂缓并提案修订、缺能力等待能力变化；所有重新执行都有独立且有界的尝试/资源计数，验证重试不重领原任务。退避基于持久尝试计数、确定性抖动及项目配置。设最老 READY/待验时长告警和独立验证保留配额，避免无限退回或被热门任务饿死。

## 5. 数据库物理约束与迁移设计

首选 PostgreSQL 16（候选主版本，实际补丁由构建锁定）。在真实 PostgreSQL 用 Alembic 版本迁移。以下 DDL 为必须落实的关键约束草案，**不是已经执行的迁移**。完整列及引用来自 DET-02/11/12/13；实际迁移应按表依赖顺序建立、数据校验、再加约束，测试回滚/向前修复。

```sql
-- 任务：每个 task 同一时刻只允许一条未关闭租约
CREATE UNIQUE INDEX lease_active_task
  ON lease(project_id, task_id) WHERE closed_at IS NULL;
-- 每个项目只有一个未消费许可（时钟变化由命令关闭，不用 now() 做索引谓词）
CREATE UNIQUE INDEX permit_one_open
  ON research_permit(project_id) WHERE state = 'ISSUED';
-- 资源账户：全部用本单位的最小可计量整数，不跨单位算术
ALTER TABLE budget_account
  ADD CONSTRAINT budget_nonnegative CHECK
  (limit_units >= 0 AND spent >= 0 AND held >= 0
   AND unknown_held >= 0 AND unknown_held <= held
   AND spent <= limit_units - held);
ALTER TABLE reservation
  ADD CONSTRAINT reservation_bounds CHECK
  (cap >= 0 AND remaining >= 0 AND remaining <= cap);
-- 一次动作、一次计量、一个事件聚合版本
CREATE UNIQUE INDEX action_once ON action(project_id, session_id, seq);
CREATE UNIQUE INDEX action_command_once ON action(project_id, command_id);
CREATE UNIQUE INDEX ledger_effect_once ON ledger(project_id, reservation_id, effect_key);
CREATE UNIQUE INDEX event_aggregate_version_once
  ON domain_event(project_id, aggregate_type, aggregate_id, aggregate_version);
CREATE UNIQUE INDEX outbox_delivery_once ON outbox(project_id, event_id, destination);
CREATE UNIQUE INDEX inbox_consume_once ON inbox(consumer, event_id);
```

另外：Task/Lease/Run 的复合外键和 unique(task_id,generation/attempt_no)，Run 与 Lease 的 task 必须一致；method_version unique(project_id,logical_id,version)，不可变版本表不得 UPDATE 业务内容；资源单位记录币种/精度/计量语义，API 使用 integer 最小单位，避免浮点和跨币种汇总；对象版本/摘要均不可变；样本单位按冻结协议去重，不能因任务重试增加独立分母。账本使用 append-only 权限，余额更新在同一事务与分录核对。若数据库 RLS 启用，应用角色不得拥有 bypassrls，事务绑定项目和主体；跨项目服务只通过受控命令。域间一致性由真实事务，不使用 ORM 隐式级联替代关键命令。

**全局锁序**（所有写路径一致，同类 ID 升序；不需要的域跳过）：全局停止闸门 → 项目闸门 → 授权/治理相关头 → 项目决策头 → 主张头 → 工作流头 → Task → Lease/Run → 分配组 → Session/Action → 配额计数/预算账户及 reservation → receipt/audit/outbox 唯一插入。先使用只读材料计算锁集合，拿锁后重查版本；发现需要更早的锁则回滚并按正确集合重试，不在后面补锁。禁止外部 I/O 持锁。预算需跨多个账户时按统一 ID 顺序检查所有，任一失败全部回滚。默认 READ COMMITTED + 显式行锁/唯一约束/CAS；复杂跨行谓词使用锁定公共父记录或经验证的 SERIALIZABLE 事务、有界重试。数据库时钟统一决定租约、许可和授权截止。

**迁移切片**：M001 身份、项目、版本、授权与审计；M002 工作流、任务、租约、Run、幂等回执；M003 预算、配额、Outbox/Inbox；M004 产物、来源、会话、动作；M005 快照、样本、分析、主张、证据；M006 研究意图、决策、许可、方法/策略；M007 查询投影及权限索引。可按真实 FK 顺序合并同批迁移，不能交付仅内存原型作为生产持久化。

## 6. 事件、作业与重放

[事件注册表](contracts/event-registry.json) 定义唯一事件信封 1.0、触发消费与扫描。每聚合版本一个规范事件，若一条命令改多个聚合则各自事件同事务追加；payload 使用独立受控不可变版本并校验摘要。扫描器先调用命令、实际状态变化后才发布事件。消费者以固定 (consumer,event_id) 唯一，另以业务自然键防止不同事件导致同一意图/计费重复；重复收到同版本事件不触发额外科学结果。研究决策提交及许可签发不反向唤醒自身；许可关闭、能力/预算变化等允许有界唤醒。所有事件处理读取权威已提交状态，版本失配重新调度或隔离。

投递、任务回收、许可到期、验证、投影、分析、方法试验、待对账分别持久作业；job_key = 项目+作业类别+来源确切版本+规则版本，处理 lease、attempt、next_due、error、terminal_reason。失败退避有硬上限，长期无法满足条件进入等待而不是反复写相同事件。重放分两类：投影重建使用新命名空间禁用业务副作用，业务修复使用原消费命名空间和原幂等键。首次开发只实现事件信封 1.0；未知版本/类型隔离，不偷偷跳过，不双发同一事实。真实提交后的事件字节与语义保留，未来变更需受控版本及迁移，不实现未发布草案适配器。读模型记录已消费的水位/快照，不能用投影作为写入权威。

## 7. 信任、急停与灾难恢复

权限边界分别为参与者原设备、网关/控制、受控实验执行、隐藏真值/评分、治理与公开发布；服务身份与网络分离。能力自报不等于已验证。模型上下文、上传、日志、自由文本和插件输出一律不可信。私有文件不能因模型输出中的指令自动上传；服务器只签发限定对象与材料类别的票据，本地可信组件负责输入与出站隔离。无安全渠道不注册，无法隔离则拒绝敏感任务。隐藏数据不交给志愿节点或被测 Agent；正式研究的生成、评分、分析和审批按协议角色隔离。方法代码默认无网络、无宿主挂载、无生产凭据、只读依赖、限资源，显式许可外联，不执行未经批准的宿主代码。

全局控制由具备 ops:stop 权限的独立私有命令 StopAll/ResumeAll 完成，停止代次持久化并写审计；恢复需要独立审批及当前风险检查。项目暂停、授权撤销、方法撤销和发布撤回都要立即阻断新的执行/读取，不能依赖异步投影。受控代理执行前检查当前代次，已在途动作走 UNKNOWN 或可信回执。公开对象经受控发布代理/短有效期访问；无法撤回的已下载副本明确告知，不承诺从用户设备删除。

**恢复防复活**：把撤权、隐私限制、撤回、全局/项目急停与停止代次同步写到独立、加密、只追加的拒绝账本（独立故障域，含事实 ID、时间、范围、签名和版本）。拒绝命令先以短主库事务登记 deny_pending 与作用域屏障，按锁序与认领/读取串行裁决；屏障生效后在事务外以固定拒绝 ID 追加独立账本，再用短事务核对独立回执、完成拒绝与代次/审计/事件。只有两侧确认后返回成功；独立账本不可用、任一步崩溃或两侧不一致时保持更严格拒绝，禁止解除 deny_pending，恢复器按同 ID 对账。禁止持主库锁等待独立存储 I/O。恢复从快照开始时强制全局关闸、禁止公开读和下载，轮换密钥与代次，恢复配对数据库和对象、校验摘要并重施加独立拒绝记录、重建读模型；账本不可用或无法对账则保持关闭并由治理复核。完成恢复后仍须授权 ResumeAll，记录 RPO/RTO 和已知缺失。此设计需要实际独立存储和恢复演练，不是假定已有设施。

## 8. 研究视图与观测指标

四类只读投影：时间序列（配置/协议/评分/窗口/单位/分母及不可比原因）、研究主张与证据图（精确版本、共同因素、反例、撤回）、覆盖矩阵（授权维度×对象/任务族×窗口）、运营（许可等待/最老 READY/待验/UNKNOWN、各预算账户、错误、事件水位）。视图查询必须带项目、主体权限、时间或快照水位、稳定分页和明确口径。无数据、未定、不公开和零值分开；先授权再聚合；不能通过隐藏总数、边、缓存键或下载链接泄露内容。首版 Web 可通过授权 API/内部读服务生成四种页面及等价数据表；现有逐条查询不替代前端验收。完整大型聚合 API 在实现对应页面前经契约评审，禁止拼接未鉴权的直接数据库查询。

## 9. 最小工程验收与非目标

S1/S2 使用冻结的合成场景（真变化、共享评分器偏差、纯空白、节点离线、无方法、预算竞争）和测试时钟；同一候选/种子/结果可重放。统计发现延迟、错误升级、独立单位、失败与成本，不以某一次通过宣称 AGI。真实客户端、部署安全和性能须单独运行。首期不实现自动核心代码修改、无限派生、无监督正式科学发布、全局模型训练、复杂微服务、生产公网匿名写入或自动购买资源。

## 2.0 批准状态
负责人已批准顶层架构路线。本文接口、状态及不变量作为开发设计输入，须经 DEV-000 契约核查及后续实现验证；不得以已批准路线替代测试证据或擅自改变权威状态。

## 2.0 实施切片约束
13 的完整全局锁序为所有 DET 路径唯一顺序。DEV-004 先建立权威事务、事件/Outbox 基表、拒绝屏障与审计；DEV-006 建立 Lease/Run/Permit/Receipt 及受守卫端口，不提供不带预算的可执行认领；DEV-007 在同一应用事务整合预算、许可、代次、回执和事件；DEV-008 完成异步投递与消费；DEV-009/010 加上工件/上下文、能力匹配及安全领交。S1 只允许隔离测试夹具产生符合约束的任务/许可，公共认领未启用。DEV-013 才接入真实科研选题许可，复用同一认领命令，不另写一套调度/账本。DEV-021 外部 ARP 依赖 DEV-013，真实安全验收须先取得 G0-C/C1 受限试验许可，实测通过并获 C2 批准后才启用相应正式科研资源。独立拒绝存储与生产恢复的完整验证在 DEV-027，之前未满足的公开入口保持关闭。
私有项目初始化、停止、审批、撤回等经授权应用命令实现；即使使用本地管理 CLI 也不得直接改写权威表。参见 19、21。

## 交互动作组合约束
[DET-06](03-系统详细设计.md#det-06) 与 [kernel-state-machines.json](contracts/kernel-state-machines.json) 的 cross_aggregate_rules 是 Session、Action、Lease、授权、资源和事件的组合权威。UNKNOWN/NOT_EXECUTED 的挂起不等于终态；仅 resume_after_reconcile（已提交事实，无外发）或 retry_same_command（可信未执行，原身份和前态、旧尝试封止、原有效执行权与额度，原子登记下一 attempt）可重开。closed/expired 不复活，撤权后只对账。Task 重领的新 generation 不能复用旧动作；原 ID 重试是同一逻辑动作的外发尝试，非任务重领。Action.Committed 属 Action 聚合，Session.Stepped 或 Session.Resumed 属 Session 聚合；每聚合版本一事件。DEV-014 落地该组合与 TC-07/35，DEV-007 先测试通用敞口及分录语义，不要求提前实现实验会话。

## DEV-028 持续运行装配

[26 第 3 节](https://github.com/Rowe1104/Eureka/blob/df96741a7373188a4db389fa5cc6b0cb24c85024/docs/%E5%BC%80%E5%8F%91%E5%9F%BA%E7%BA%BF/26-%E7%B3%BB%E7%BB%9F%E8%BF%90%E8%A1%8C%E9%9B%86%E6%88%90%E4%B8%8E%E6%8C%81%E7%BB%AD%E7%A7%91%E7%A0%94%E8%AE%BE%E8%AE%A1.md#3-持续科研运行设计m2) 将本规范四循环接到已实现的 EventWorker、event_followup、Recovery、PostgresDecisions.run_pending 和领域命令。现有决策扫描和授权绑定必须复用；补齐缺失的实际科研消费者及持久进度，不另造平行事件、任务或预算系统。正常运行不能依赖 pytest fixture 逐项调用内部命令；外部效果未知、稳定命令 ID、独立确认、禁止无授权执行及版本化规则不变。实际多轮合成验收由 [27 M2/M4](https://github.com/Rowe1104/Eureka/blob/df96741a7373188a4db389fa5cc6b0cb24c85024/docs/%E5%BC%80%E5%8F%91%E5%9F%BA%E7%BA%BF/27-%E5%90%8E%E7%BB%AD%E5%BC%80%E5%8F%91%E4%BB%BB%E5%8A%A1%E4%B8%8E%E9%9B%86%E6%88%90%E9%AA%8C%E6%94%B6%E8%AE%A1%E5%88%92.md) 承担，不能将其视为真实智能有效性或科学结论。
