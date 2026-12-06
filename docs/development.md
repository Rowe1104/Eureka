# Eureka 开发环境（含 S0 历史实施记录）

**当前状态（核查 main@024a082b）**：以下保留各 DEV 切片的原命令和历史验证边界。默认 Compose/API 仅提供基础进程与公共 Web 外观；已经存在的 ARP 和私有 Web 适配器目前可通过相应隔离 fixture 复验，不代表完整正常运行入口。DEV-028/M1 的目标及正常启动设计见 [26](开发基线/26-系统运行集成与持续科研设计.md)、[27](开发基线/27-后续开发任务与集成验收计划.md)，实施后补充实际命令、配置与测试。现有历史报告不改写。

## DEV-020 私有策略命令

`PostgresStrategies` 接受已认证的项目命令上下文。项目管理员调用 `propose(ctx, ranker)` 冻结基线、候选、轮换、种子、预算、合成场景及退化阈值，随后调用 `evaluate(ctx, candidate)` 运行同场对照。另一名管理员用 `results(ctx, evaluation)` 查看持久化结果，再以 `review(ctx, candidate, assessment)` 独立签署。留出对照超出阈值时，宿主保存失败结果。每项写入均使用独立的 command_id，重试沿用原 ID。

持有效 `policy:write` 授权的治理主体调用 `activate(ctx, strategy, reason)`，首次激活的 expected_version 为 0，后续传当前激活版次。候选作者不能批准自己的候选。激活历史版本使用同一命令，追加新记录。项目锁串行化激活、选题提交和认领。未消费许可在切换事务内关闭，下一轮重评，已消费的 Run 和账目继续绑定原轮次。

TC-29 使用 DEV-018 的已签名行为协议观察步骤，在空白、真实变化、评分偏差的合成池上比较首版分数、候选及同通道先进先出。变体仅影响通道内排序，`cost-aware@1` 将成本档惩罚从 1 倍改为 3 倍。试验报告保存各臂已选意图、花费、误升级、漏检、发现轮次、最长通道等待和逐场差值。样本限于预登记的六个小场景，结果只用于演示审批流程。

验证入口为 `pytest -v tests/integration/test_strategy_versioning.py`。迁移 `m013_strategy` 保留既有决策快照及许可摘要。有试验或激活历史时保留迁移头与数据卷，使用私有命令恢复已批准策略或向前修复。

## 启动与关闭

使用 Docker Engine 28 或更新版本和 Docker Compose v2。将仓库根目录的 `.env.example` 复制为 `.env`，保留开发专用凭据，按需修改 API 和 Web 的宿主端口。命令从仓库根目录执行。

```bash
docker compose -p eureka-dev config --quiet
docker compose -p eureka-dev up --build --detach --wait --wait-timeout 120
docker compose -p eureka-dev ps --all
```

默认 Web 为 `http://127.0.0.1:3000/`，API 进程健康检查为 `http://127.0.0.1:8000/healthz`。覆盖文件只在宿主回环发布这两个入口。PostgreSQL 16 和 SeaweedFS S3 在独立内部网络上运行。开发环境关闭 SeaweedFS 的遥测、WebDAV 和管理界面。API 与 Web 没有存储凭据。Worker 只加入数据库内部网络，使用本库独立的事件服务身份。已有开发栈须在本地 `.env` 配置 `EVENT_WORKER_PASSWORD`。真实模型调用仍默认关闭；正常 API 业务装配和私有 Web 项目宿主配置待 DEV-028/M1 接通。ARP 与私有 Web 的当前隔离验证见 [DEV-022](验收/DEV-022-通用Agent离线接入.md)、[DEV-025 Essence](验收/DEV-025-Essence工作台.md)。

SeaweedFS 是本地 S3 兼容实现。开发候选 MinIO 社区版上游已归档，SeaweedFS 按 Apache-2.0 许可提供可固定摘要的官方镜像。对象写入、读取、匿名拒绝和重建持久化由实际 S3 客户端检查；生产存储供应商和细分桶权限待相应 DEV 任务。

```bash
docker compose -p eureka-dev run --rm migrate alembic current --check-heads
docker compose -p eureka-dev down
```

`migrate` 在 PostgreSQL 接受连接后使用开发专用迁移身份执行 `alembic upgrade head`。启动 API 需要此命令成功完成。M001 创建权威表及该库专用的内核角色。开发迁移身份使用数据库初始化角色。

## DEV-004 项目事务

本切片覆盖 ADR-001/003/012、FR-02/10、INV-003/015/017/018、SEQ-12/13 和 TC-02/10/13/28/34/35 的项目事务部分。应用端口在 `eureka.dare.application`，PostgreSQL 适配器在 `eureka.dare.postgres`。只有私有组合根可以调用。调用方从已认证身份及其凭据产生 CommandContext。DBA 在受控环境配置具名主体及其项目创建或全局停机权限。迁移不预置身份、授权、登录凭据或对外路由。

项目初始化登记首版政策、初始治理授权及审计。具备相应权限的治理主体可发放限定项目的授权、追加政策、暂停或恢复项目、撤权。授权记录区分主体、授权者、同意版次、范围、时限和模式。当前命令只发放认领上限为零的授权。非治理主体只可获项目读取范围。政策、协议、插件版本保留逻辑名、修订、批准主体及清单摘要、Schema 摘要、签名引用；本切片提供项目政策头及其 CAS。后续版本启用工作流分别由对应 DEV 接入。

各事务在 READ COMMITTED 下按全局闸门、项目闸门、授权 ID 升序持锁，锁后以数据库时钟重验授权、权限和代次。写权限仅授予数据库专用的 NOLOGIN、NOBYPASSRLS 内核角色 `eureka_kernel_<数据库 OID>`，适配器在每笔事务内切换为此角色并绑定项目及主体。项目表启用 RLS，项目内引用使用复合外键。受信任的内核登录仅需此角色的 SET 权限；API、Web、Worker、插件及执行器均不持有该身份。隔离测试由专用迁移管理员连接并在命令入口切换角色。

已提交的政策版本、审计、事件和拒绝事实对内核角色只追加。状态变更、审计、正式 1.0 事件及一条 `domain` Outbox 记录同提交。数据库视图 `event_envelope` 以调用者权限读取事件信封，同一行保存不可变载荷字节与 SHA-256。新的项目授权以 `Policy.Updated` 记录其访问政策；撤销使用 `Authorization.Revoked`。DEV-008 接入订阅扇出、Inbox、投递及回放。DEV-006/007/010 负责认领、执行授权及预算。

拒绝命令使用 command_id 作固定事实 ID。第一笔事务持久化 deny_pending、即时作用域屏障及审计。独立账本端口在提交后追加并验证签名回执，第二笔事务核对事实、摘要和版本，更新代次或撤权版本并追加确认、审计与事件。失败保留屏障。受信恢复器可在进程重启后按项目及事实 ID 取回原事实，再以同一独立回执完成确认。全局 StopAll 还要求具名系统停机权限。当前没有生产独立账本适配器，生产灾备和含独立审批、风险检查的 ResumeAll 属 DEV-027；全局停机后保持关闭。实库测试中的独立回执使用合成值。

隔离验证使用锁定的 PostgreSQL 16 容器。事务与迁移用例各自新建随机测试库，结束时回收该库和专属角色。持久性用例将未确认的拒绝事实写入测试栈，验证独立开发栈不可见，并在数据库容器重建后使用原凭据复核屏障。其余用例覆盖复合外键、RLS、追加写权限、旧凭据、重放、暂停与业务命令互斥和 Outbox 写失败整笔回滚。测试通过 `pg_blocking_pids` 确认阻塞关系。标准入口为 `bash tools/check_compose.sh`；已启动的隔离验证栈可定向运行以下命令。

```bash
docker compose --env-file .env.test.example -f compose.yaml -p eureka-test run --rm verify pytest -v tests/integration/test_authority.py
```

迁移演练包括空库升级、降至 base、再升级及已有权威数据时拒绝降级。M001 含任何主体或项目后，应用回退应保留数据库卷及迁移头，用后续向前迁移修复；恢复备份另走 DEV-027 验收。

`down` 停止并移除该项目容器及网络，保留 PostgreSQL 和对象存储的命名卷。再次启动时使用同一项目名和配套环境。回退工程代码时先对对应项目执行 `down`，保留原卷及配置。

## DEV-005 工作流修订与任务状态

私有端口 `WorkflowTransactions` 使用 DEV-004 的项目管理授权、闸门、锁序、重放校验与事件事务。创建工作流时以版本 0 登记空根修订。在当前 DAG 头上提交新修订须提供原因、新任务包的确切引用和 SHA-256、已有任务的显式引用及依赖条件。节点 ID 标识一次任务实例。引用节点沿用原结果，依赖评估始终读取任务出生修订。旧端点不能被重新连入，也不能以原 ID 重建。暂停、恢复和归档比较工作流行版本，修订比较 DAG 头，任务命令比较任务行版本。事件记录相应聚合的行版本。

前驱满足成功（ACCEPTED）、失败处理（REJECTED 或 FAILED）或完成（任一终态）条件后，私有评估命令可将探索任务置为 READY。若某个终态使条件永远不可满足，命令取消该后继并记录原因。正式任务等待冻结核验接入。DEV-008 接入事件驱动的后继评估；DEV-012 将空根接入目标创建事务。任务状态机逐边对照 1.0 契约，DEV-005 可写路径仅包括创建、依赖评估和 CREATED/READY 的取消。Lease、Run、许可及认领的组合事务由 DEV-006～010 承接。

M002 的第一段迁移为 `m002_workflow`。节点映射和依赖只能在创建该修订的数据库事务中追加。复合外键校验同项目、工作流及修订，内核角色无权改写任务绑定或删除历史。空工作流库可降回 M001；已有工作流时降级会失败，保留迁移头并向前修复。集成用例在 Compose 的独立 PostgreSQL 16 数据库执行，锁竞争通过 `pg_blocking_pids` 观测；RUNNING 和 FAILED 使用测试管理员设置的隔离行夹具。

## DEV-006 认领事务与租约围栏

`PostgresExecution.claim` 是私有认领命令。认领取得项目写锁，锁定当前许可、工作流和任务，复核授权范围与领取上限、策略和停止代次、任务原修订的依赖、任务行版本、许可版本和数据库截止时间。正式任务须等冻结核验接入。领取预算、材料授权或能力匹配尚未接入时，命令拒绝认领。运行配置没有放行开关，内核数据库角色也不能签发许可。

隔离测试库由迁移管理员创建合成许可和限次授权，pytest 在该用例内替换尚未接入的准入检查。夹具运行同一个认领命令。许可消费、任务代次、Lease 和 Run、不可变回执、两个领域事件、Outbox 及审计一次提交。许可引用确定的决策、意图和成本上限版本。实际选择水位、游标与预算分别由 DEV-013、DEV-007 接入。项目写锁会串行化同项目的认领。

持有当前读取授权的同主体重试可领取原回执和原截止时间。执行写入还须复核 Lease、Run、任务、领取者、授权版本、停止代次、当前代次和数据库时钟。过期立即封止，无需先运行回收器。私有提交命令在材料核验和结算接入前一律拒绝。DEV-009/010 接入材料与匹配，DEV-011 接入超时回收与重试。没有公开领交入口。

迁移 `m002_claim` 给已有任务赋初始代次 0，增加单项目已签发许可和单任务未关闭租约的部分唯一索引，并以复合外键约束同一项目、任务和尝试。含许可或执行历史的数据库拒绝降级，回退应用时保留迁移头和卷，必要时向前修复。隔离 PostgreSQL 测试入口为 `pytest -v tests/integration/test_execution.py`，由下述 Compose 验收自动执行。

## DEV-007 预算与对账

认领从许可的 `cost_cap_ref` 读取绑定任务和政策的封存上限。每个资源账户记录范围、窗口、单位、币种及精度，全部金额和数量以最小单位整数表示。项目和参与者并发槽必须存在；指定验证域时也须占用该域的槽。并发槽跨预算窗口持续占用，直至 Run 关闭。许可签发时不占额。认领按账户 ID 顺序加锁，逐账户预留并记录分录、预算事件与 Outbox，和 DEV-006 的许可消费、Lease/Run、任务、回执及审计一次提交。项目写锁使同项目认领串行化。

私有预算命令 `hold_effect` 在原租约及授权有效时，以 Run、账户和效果 ID 圈占最大敞口。圈占计入已有预留的 UNKNOWN 部分。治理主体通过 `reconcile` 引用同项目、同 Run、同账户和同效果的已核实计量凭据，将实际用量转入 spent。重复效果只结算一次，矛盾或超上限的凭据拒绝入账。Run 仍有效时，圈占与实耗的差额留在原预留中。关闭命令在封止 Lease 和 Run 的事务内调用 `close_reservations`。已关闭 Run 可由 `release_closed_run` 幂等补办释放。两条路径都保留未决敞口，其后对账释放差额，原窗口和执行权不变。

M003 的第一段迁移为 `m003_budget`。预算表使用项目 RLS、复合外键、守恒约束与逐效果唯一分录。内核运行角色只读预算配置、封存成本上限和计量依据。隔离测试管理员提供配置、许可及合成凭据。材料授权和能力匹配属 DEV-009/010，回收调度属 DEV-011，真实决策许可及派生流程由后续科研任务接入。当前没有真实执行入口或外部支出。已有账户或上限数据时迁移拒绝降级；回退应用保留迁移头与数据卷，用向前迁移修复。

隔离 PostgreSQL 用例 `tests/integration/test_budget.py` 覆盖 TC-10/32/35 的资源部分。两个任务经单许可依次竞争最后一份额度或并发槽，通过 `pg_blocking_pids` 确认等待，再核对失败方和各账户。认领写入逐点注入故障，结算后按账户重算分录与预留。Compose 的写入、独立开发栈和重建阶段还验证 UNKNOWN 持久化与按原证据结算。

## DEV-008 事件恢复

适用 ADR-001/013、FR-03/07/10/12、INV-010/015/016/017、SEQ-01/12/14、F-05/06 和 MVP-K04。M003 在已有 Outbox 上记录数据库时钟租约、尝试、水位确认、下次投递时间和终止原因。开发迁移容器仅为本库的事件角色开启登录。该角色可发现待投递行，按项目读取权威事件元数据并写消费进度，没有权威业务表写权限。

Worker 根据正式 1.0 注册表路由。每次消费将 Inbox、聚合投影头和待处理作业原子提交，随后单独确认 Outbox。接续作业由项目、消费者、聚合和来源版本、规则版本唯一确定。尚无业务处理器的作业停在 `awaiting_handler`。连续版本每批最多补读 64 条。缺前序、未知版本或类型、信封与权威记录不符时保留原投递及隔离原因。事务失败最多尝试五次并按 2、4、8、16 秒退避。

内部恢复命令在开发栈根目录运行。用项目 UUID、事件 UUID 和新建的命名空间 UUID 替换占位符。

```bash
docker compose exec worker python -m eureka.worker rebuild PROJECT_UUID NAMESPACE_UUID
docker compose exec worker python -m eureka.worker repair PROJECT_UUID EVENT_UUID
docker compose exec worker python -m eureka.worker repair PROJECT_UUID EVENT_UUID --namespace NAMESPACE_UUID
```

同一重建请求复用首次提交的快照成员，仅生成该命名空间的 Projection 回执及聚合水位。业务重投沿用原消费键。检查 `outbox.delivered_at / last_error / terminal_reason`、`event_quarantine` 及 `event_projection.version / event_id` 可区分完成、缺序和隔离。已产生消费历史时保留迁移头与数据卷，停 Worker 后向前修复。空库可用 Alembic 降至 `m003_budget`。

| 用例 | 本切片的实库断言 | 后续责任 |
| --- | --- | --- |
| TC-10 | 已提交 Task v3 先投递，补齐 v1/v2。认领预算的六笔账户变化各登记一次 Decision 作业。重投与投影回放保留任务、Run、预留、费用及原回执。 | 材料、匹配及执行由 DEV-009/010 接入，S1 回收由 DEV-011 验收，Session/Action 属 DEV-014。 |
| TC-13 | Worker 在消费提交后、确认前退出，重领后效果唯一。数据库与 Worker 重启后从持久队列完成原投影快照。空库迁移往返、有消费历史拒绝降级。 | 成对 DB/对象恢复、告警、旧权利封止、RTO/RPO 及生产恢复由 DEV-027 验收。 |
| TC-33 | 使用已提交的政策、工作流、任务、许可关闭及预算事件。传输副本的未知版本/类型进入隔离，修复后按原键消费。注册表覆盖能力/预算/许可路由并排除决策自唤醒。DEV-006 夹具直接插入首版许可，消费其 v2 关闭记录时隔离缺失前序。 | 能力变化生产端属 DEV-010，真实许可签发及决策重评属 DEV-013，方法候选及激活属 DEV-019。 |

## DEV-009 工件与材料

本切片对应 FR-02/07/11、AR-03、INV-003/004/019/020/030、SEQ-03/04、F-14～16、MVP-K05 及 TC-11/19/28 的服务端断言。

`PostgresAuthority.issue_grant` 可随一次授权登记材料策略、输入模式、允许的输出类别、目标、总字节上限和选定版本。扩选须签发新授权。私有 `PostgresExecution.claim` 按当前任务包与同意版本取交集，将实际输入的顺序、版本、摘要、任务版次和政策随原认领事务封存。每次读取都检查当前租约与授权，可返回至多 100 项，每项上限 4096 字节。来源查询的两个端点均须出现在当前获准清单内。

开发栈使用三个独立版本桶。配置 `.env.example` 中的独立材料服务身份后，`material-buckets` 初始化隔离暂存、材料和隐藏真值桶。材料服务身份只操作前两个桶；客户端不持有 S3 凭据。条件代理仅向有效租约返回单对象票据，截止取五分钟、同意和租约截止的最小值，累计已发票字节计入授权限额。隔离暂存由桶生命周期回收。M004 私有提交支持冻结的闭合 JSON 对象，字段为整数、布尔或列举字符串；服务端核对字节数、SHA-256、媒体类型、解码、字段和枚举值。

对象 I/O 位于数据库锁之外。读取在返回内容前复核权限；提交在写入不可变对象版本后重新锁定并核验。工件、实际输入来源边、任务迁移、租约/Run 关闭、剩余预留释放、回执、事件与 Outbox 同事务提交。未决敞口继续按 DEV-007 对账。失败重试只引用先前校验通过的确切版本。撤权或数据库失败留下的无引用副本不能通过材料端口读取。私有管理命令 `discard_expired_upload` 按项目和票据复查无权威引用，可在票据过期两天后删除孤儿对象的确切版本。

| 测试 | 本阶段实测边界 | 后续责任 |
| --- | --- | --- |
| TC-11 | 材料代理读取隐藏桶被存储拒绝，隐藏输入阻止认领，跨项目 FK 和读取拒绝。 | 验证者身份、协议评分、独立治理发布、更正及公开读侧。 |
| TC-19 | 实际条件 PUT 与固定版本 GET，类别、目的地、选定清单、限额、过期、篡改、额外字段、对象 I/O 与撤权竞态。 | 客户端本地目录、出站约束、真实用户同意与撤回由 DEV-021/022 验收。 |
| TC-28 | 来源按实际输入登记，后续 Run 按当前清单查询，来源写失败回滚，幂等重试，原版本及 UNKNOWN 保留。 | 科研提案、主张关系与查询投影由后续对应任务验收。 |

复验入口为 `bash tools/check_compose.sh`。定向用例为 `pytest -v tests/integration/test_materials.py`。S1 测试管理员提供任务包、模式、材料 Schema、合成许可与能力匹配夹具。DEV-010 接入能力匹配与受控执行，DEV-013 接入真实许可，外部领交保持关闭。有材料历史时回退应用须保留 M004 迁移头和对象卷，向前修复。

## DEV-011 租约回收与 S1 验收

私有命令 `PostgresExecution.release` 核对当前租约身份与数据库截止时间。提交、交还、回收均在关闭事务内追加唯一 `Run.Closed` 和 Outbox，释放普通预留并保留 UNKNOWN。重试使用原政策、冻结计划和全新许可。原政策被替换时，治理扫描以 `policy_changed` 取消仍在租约或退避中的旧任务，保留原 Run、许可和账本。

Compose 服务 `recovery` 运行私有 DARE 命令宿主 `python -m eureka.recovery`。它只加入数据库内部网络。将新的 `RECOVERY_PASSWORD` 放入本地 Compose 环境，与迁移和事件 Worker 的凭据分开。开发迁移容器为该库设置单独的 NOINHERIT 登录；仅此私有宿主可在事务内切换为内核角色。事件 Worker 继续使用独立事件身份。

测试管理员用 `recovery_binding` 显式绑定一个已获准的治理身份。每行保存项目、主体、grant、同意版次、全局代次和项目代次；初始为空。每轮按项目分页，每次调用重新检查实际权限、到期、停止闸门和代次。授权过期或代次变化后须由管理员重新核对绑定。若单项目事务失败，从该项目绑定的 `failures`、`last_error`、`retry_at` 查看连续失败次数、拒绝码或 SQLSTATE、下次扫描时间。其他项目继续运行。连续五次失败后，故障项目每分钟复试一次，成功后自动清除故障进度。切换应用版本时先停止 `recovery`，保留已有事实、数据库和对象卷。场景、实库命令与证据见 [DEV-011 S1 验收记录](验收/DEV-011-S1.md)。


## 隔离验收

在有 Docker 和 Bash 的 Linux 或 WSL 环境，从根目录执行隔离验收。

```bash
bash tools/check_compose.sh
```

脚本一次构建运行、Web 和验证镜像，为不同 Compose 项目复用这些镜像。各项目使用自己的网络和命名卷。为避免 4 核 runner 在并发数据库迁移时争抢 CPU 与磁盘 IO，脚本先顺序完成 M2/M3 研究栈验收与 `test` 项目的 `write` 阶段（不发布端口，验证容器执行正式契约校验、Alembic 环境检查及全量集成测试），再在 `write` 完成后于后台启动独立的 M1/M4 私有入口验收（`check_private_compose.sh --prebuilt`），与单进程轻量的 `dev`（`empty`）及重建后的 `test`（`persisted`）阶段并行执行，并在日志中打印各阶段耗时。三个阶段均动态收集完整集成测试：`write`（或未设置 `EUREKA_SMOKE_PHASE`）完整执行串行栈级用例与并行隔离库分片；`empty` 与 `persisted` 100% 保留串行栈级及跨阶段持久化用例，跳过与阶段无关的隔离库用例并在摘要中输出执行与跳过计数。脚本停止测试项目并保留命名卷，GitHub-hosted runner 结束时回收隔离环境。

修复失败时，先从 Actions 日志定位 M1、`write`、`empty` 或 `persisted`，再复制失败节点的 pytest ID。M1 可单独运行 `bash tools/check_private_compose.sh`。隔离库分片中的单个失败可按下面的方式在真实 PostgreSQL 和 S3 上复现。将 `node` 替换为日志中的 ID，也可指定整个测试文件。

```bash
stack=(docker compose --env-file .env.test.example -f compose.yaml -p "eureka-s0-debug-$$")
node='tests/integration/test_migration_heads.py'
"${stack[@]}" build migrate web verify
"${stack[@]}" up --no-build --detach --wait --wait-timeout 120
"${stack[@]}" run --rm verify python -m pytest -xvv -- "$node"
"${stack[@]}" down --timeout 10
```

排查 `empty` 的开发环境差异时，对新的 debug 项目改用 `.env.example` 并加入 `-f compose.override.yaml`，启动时设置 `API_PORT=0 WEB_PORT=0`。对需要保留现场的栈级节点，使用 test 项目并保持节点原有顺序。先 `stop recovery`，以 `run --rm -e EUREKA_SMOKE_PHASE=write verify python -m pytest -xvv -- "$node"` 写入；随后 `stop worker`、`down --timeout 10` 后用原项目名重新 `up --no-build --detach --wait --wait-timeout 120`，以 `EUREKA_SMOKE_PHASE=persisted` 复验同卷。若问题涉及多个节点的交互，按日志顺序传入相应 ID。

应用依赖由 `uv.lock` 和 `apps/web/package-lock.json` 锁定。容器基础镜像按版本和摘要锁定。开发镜像及软件安装需要访问各自公开包源和镜像仓库。

Web 关闭 Next.js 自动写入 Agent 说明和升级指导的功能。仓库的 Agent 开发约束由根目录规范维护。

## PR 检查与人工审阅

PR 代码审查通过 GitHub Codex Review 完成。触发、复审和最终提交的证据记录见[项目代码审查指南](code-review.md)。

| 检查 | 必须通过的验证 |
| --- | --- |
| `S0 Python` | 锁定安装、Ruff 格式与 lint、mypy strict、单元测试、DARE 静态导入边界、wheel 和源码包构建 |
| `S0 Web` | npm 锁定安装、Prettier、ESLint、TypeScript strict、生产构建、开发与生产模式的 HTTP 首页及 404 |
| `S0 Compose` | 1.0 正式契约、隔离容器启动、Alembic、真实 PostgreSQL 与 S3、认证拒绝、持久化、回环暴露与 Worker 停止 |

三个检查在每个 PR 上运行，任一步失败会使对应检查失败。既有 Contract validation 工作流继续独立检查设计与契约变更。后续新增单元或架构测试加入现有目录，PostgreSQL/S3 集成测试放入 `tests/integration` 并随 Compose 运行。仿真、浏览器交互和后续故障注入套件由对应 DEV 在落地首个真实测试时接入 CI，并声明数据、隔离和运行依赖。

仓库负责人配置 main 保护及必要检查，启用 PR 和独立人工批准，提交变更后重新审查，禁止直接推送、强推和删除。保护未启用期间，由负责人逐项核对候选 PR 当前提交的三个检查以及适用的 Contract validation。出现失败、待运行、缺失检查或未解决审阅意见时，负责人暂停合并。

代码检查覆盖静态导入边界（INV-001），Compose 对应 SEQ-01 的 S0 进程与存储阶段及 INV-033 的默认配置，PR 人工审阅和 CI 对应 INV-034 与 F-20/F-21/F-24。S1 的权威状态、并发事务和恢复，以及后续真实接入、业务权限与科研验收由对应任务验证。

## DEV-010 隔离执行器

私有命令 `list_tasks` 和 `get_task` 只返回当前授权已获分配的任务摘要。每个摘要直接携带 `resources`、任务行版本和策略版本。逐单位对照任务模板、意图、封存的账户预留计划和参与者授权。任一必要上限或时限未知时保留空值并拒绝认领。计划超出任一上限时拒绝整单。预算余额、并发槽、同意与租约在原事务内复核。

隔离测试管理员配置执行器身份、验真来源、授权能力及运行环境条件。认领比对同一策略批准的能力、须保持相同的条件和须使用独立来源的条件。受控验证要求受控程序身份及已验证、已授权的隔离能力。没有可用执行器时，任务保持 READY，读取显示 `capability_unmet`，可在能力恢复后以同一许可认领。M004 增量迁移 `m004_executors` 将执行器类型和验真引用绑定到实际 Run。内核运行角色只读配置，没有配置和许可的普通数据库仍关闭认领。

仅测试装配调用 `claim → stage_result → submit`。模拟程序计数已发放的输入，受控的固定程序统计这些输入中的词数。两者只接收租约授权的上下文，宿主持有材料代理并校验提交。重试沿用原命令 ID；数据与来源落在同一提交事务中。测试使用合成任务、同意与许可，真实选题属于 DEV-013，外部 ARP 适配属于 DEV-021。

复验使用 `pytest -v tests/integration/test_executors.py`（真实 PostgreSQL 16 和版本化 S3），或运行 `bash tools/check_compose.sh`。含执行器配置或 Run 记录的数据库拒绝降级。应用回退时保留迁移头、数据库和对象卷，采用后续向前迁移修复。
## DEV-028 M1 私有运行

使用一个新的 Compose 项目名和独立本地卷。此入口运行内置的合成计数项目，提供一个只读/审查操作员、一个普通任务授权主体以及独立的扫描身份。完整测试栈继续使用原开发入口。以下命令在 Linux、macOS 或 WSL 的 POSIX shell 中执行，Docker Compose 须支持覆盖文件的 `!reset`。

```bash
umask 077
mkdir -p .local
cp .env.example .local/private.env
```

在 `.local/private.env` 中将 PostgreSQL、事件 Worker、Recovery、S3 管理、S3 材料代理和拒绝账本密码换成各自独立的随机值。S3 管理身份与材料代理身份须使用不同 access key。`TEST_VAULT_PASSWORD` 是基础 Compose 沿用的拒绝账本初始化配置名。Compose 项目仅用于这个私有环境。ARP 缺省端口是 `18443` 和 `18444`，Web 缺省端口是 `3000`，均绑定到 `127.0.0.1`。通过 `ARP_PORT`、`ARP_OBJECTS_PORT`、`WEB_PORT` 可调整端口。

```bash
private=(docker compose --env-file .local/private.env -f compose.yaml -f compose.private.yaml -p eureka-private)
"${private[@]}" up --detach --wait postgres objects deny-vault
"${private[@]}" run --build --rm --no-deps migrate
"${private[@]}" run --rm --no-deps material-buckets
"${private[@]}" run --rm --no-deps private-bootstrap
"${private[@]}" up --build --detach --wait
"${private[@]}" exec -T api python -m eureka.private_runtime status
```

引导在 PostgreSQL 中通过已授权内核命令建立项目、许可、初始目标和到期观察窗，并装入固定版本的合成方法、策略及有限资源。运行时以既有 Outbox Worker 和 Recovery 决策扫描消费已提交事件。Reference client 完成授权注册后，扫描按真实匹配和预算发出许可。引导可原样重试。已初始化时只核对项目、配置和账本绑定，不续期、不授予新权限，也不改写旧版本。保留配置与证书卷、主库卷、S3 卷和拒绝账本卷。Studio 通过内部 HTTPS 代理访问私有宿主，Web 容器只挂载公开证书卷。

### 登录、授权与提交

在私有终端执行下面的命令，将两个凭证文件和证书存到与其他会话分开的目录。两个凭证分别用于 Essence 登录和 `/participate` 授权。短票也须在该目录内用仅本人可读的权限保存。浏览器需信任该本地证书方可访问 HTTPS 授权页。

```bash
mkdir -m 700 .local/private-client
"${private[@]}" exec -T api python -m eureka.private_runtime ca > .local/private-client/ca.pem
"${private[@]}" exec -T api python -m eureka.private_runtime browser-code > .local/private-client/browser-code
"${private[@]}" exec -T api python -m eureka.private_runtime owner-token > .local/private-client/owner-token
export ARP_STATE="$PWD/.local/private-client"
export ARP_CA="$ARP_STATE/ca.pem"
export ARP_ORIGIN=https://127.0.0.1:18443 ARP_OBJECTS=https://127.0.0.1:18444
curl --cacert "$ARP_CA" "$ARP_ORIGIN/readyz"
```

在 `http://127.0.0.1:3000/studio` 输入 `browser-code`，验证实际项目时间线、运行和预算可见。打开 `https://127.0.0.1:18443/participate`，核对合成范围，输入 `owner-token`，批准一次并保存 `handoff.json`。从已安装项目的 Python 3.12 环境执行以下步骤。`list` 可能需要等一个决策扫描周期，领取时使用 `list` 返回的 `task_id`。

```bash
chmod 600 "$ARP_STATE/handoff.json"
python -m eureka.arp_client register
python -m eureka.arp_client list
python -m eureka.arp_client claim <task_id>
python -m eureka.arp_client context
python -m eureka.arp_client submit 1
python -m eureka.arp_client revoke
```

合成任务提交状态是 `SUBMITTED`。本切片没有自动独立验证和后续多轮科研。管理、授权和客户端的代次由现有内核校验；停止或撤权后的恢复遵循已有流程。`/healthz` 表示进程存活，`/readyz` 检查迁移头、配置/持久项目、确切 S3 源版本与独立账本。授权的 Studio 运行面板和容器 `status` 命令提供研究状态；无可领任务可处于正常等待。认证、上传和材料均不走普通访问日志。

### 同卷重启和回退

先停止接入流量，再关停其余容器。合成客户端应先提交、释放或停止。在途租约的失联与到期由 Recovery 按现有规则处理。保留所有命名卷、原环境文件和项目名。

```bash
"${private[@]}" stop web api private-objects private-workspace
"${private[@]}" down --timeout 10
"${private[@]}" up --detach --wait
"${private[@]}" exec -T api python -m eureka.private_runtime status
```

重启后登录同一项目核对原任务和观察源。回退时关闭私有栈，保留这些卷，使用上一个已批准的构建和独立的开发项目名。M1 没有新的数据库迁移，历史账本和对象版本随原卷保留。数据库或对象事故的复原走 DEV-027 配对恢复；此本地宿主的卷隔离不代表生产故障域隔离。引导身份有效期为 30 日，证书有效期为一年，长期续期与灾难恢复后的私有部署重绑定留待独立运行工作。

`bash tools/check_private_compose.sh` 在独立 Compose 项目运行空库引导、真实登录领交与同卷复验，也是现有 Compose Actions 的新增步骤。验收只使用合成内容和无外部模型的计量路径。M2 多轮、M3-min 的扩展联调、M4 独立参与者和相应 C1/C2/G0-D 另行核收。

### 私有 Studio 的执行器资源

在 Studio 的「运行 → 执行器资源」查看当前项目有效登记的执行器、验证与授权能力及当前准入限额。普通运营身份只读。离线模型的输入项数、UTF-8 输入字节数和响应字节数来自现有执行器实现。

如已批准在**隔离合成栈**中启用资源配置，用当前项目的 Compose 命令执行以下操作。首次引导或已有私有项目均可使用同一入口。重复引导保留原访问码，已有宿主须重启工作台服务以加载凭据。

```bash
umask 077
mkdir -p .local/private-client
"${private[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --resource-admin
"${private[@]}" restart private-workspace
"${private[@]}" exec -T private-workspace python -m eureka.private_runtime resource-admin-code > .local/private-client/resource-admin-code
```

访问码映射到该合成项目已有的管理员授权，仅在私有 Studio 使用。通过私密渠道交付访问码。保存设置时重新核对当前授权、目标登记和配置版本。停用、运行时限、各单位限额只影响后续决策与认领。新配置上限受原登记约束，正在运行的租约、Run 分配和预留按原条件结算。工作台只提供已登记资源的准入设置。

恢复时以当前配置版本重新保存上一组限额或恢复准入，并保留历史修订。迁移 `m018_executor_controls` 在空配置表时可降级。已有控制记录时保留数据卷、迁移头及施行这些限制的应用版本，必要时停止认领并向前修复。通过 `tests/integration/test_executor_resources.py` 复验项目、授权、配置持久化与实际离线模型结算。
