# S0 开发环境

## 启动与关闭

使用 Docker Engine 28 或更新版本和 Docker Compose v2。将仓库根目录的 `.env.example` 复制为 `.env`，保留开发专用凭据，按需修改 API 和 Web 的宿主端口。命令从仓库根目录执行。

```bash
docker compose -p eureka-dev config --quiet
docker compose -p eureka-dev up --build --detach --wait --wait-timeout 120
docker compose -p eureka-dev ps --all
```

默认 Web 为 `http://127.0.0.1:3000/`，API 进程健康检查为 `http://127.0.0.1:8000/healthz`。覆盖文件只在宿主回环发布这两个入口。PostgreSQL 16 和 SeaweedFS S3 在独立内部网络上运行。开发环境关闭 SeaweedFS 的遥测、WebDAV 和管理界面。API 与 Web 没有存储凭据。Worker 只加入数据库内部网络，使用本库独立的事件服务身份。已有开发栈须在本地 `.env` 配置 `EVENT_WORKER_PASSWORD`。真实模型调用和业务路由待后续开发。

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

## 隔离验收

在有 Docker 和 Bash 的 Linux 或 WSL 环境，从根目录执行隔离验收。

```bash
bash tools/check_compose.sh
```

脚本为验证单独创建 test 和 dev 两个 Compose 项目，使用各自示例凭据和命名卷。test 项目不发布端口，验证容器执行正式契约校验、Alembic 环境检查及真实存储测试。再以临时回环端口启动独立 dev 项目，验证 API、Web 与数据隔离，最后重建 test 项目容器并复核标记仍在。脚本停止测试项目并保留命名卷，GitHub-hosted runner 结束时回收隔离环境。

应用依赖由 `uv.lock` 和 `apps/web/package-lock.json` 锁定。容器基础镜像按版本和摘要锁定。开发镜像及软件安装需要访问各自公开包源和镜像仓库。

Web 关闭 Next.js 自动写入 Agent 说明和升级指导的功能。仓库的 Agent 开发约束由根目录规范维护。

## PR 检查与人工审阅

| 检查 | 必须通过的验证 |
| --- | --- |
| `S0 Python` | 锁定安装、Ruff 格式与 lint、mypy strict、单元测试、DARE 静态导入边界、wheel 和源码包构建 |
| `S0 Web` | npm 锁定安装、Prettier、ESLint、TypeScript strict、生产构建、开发与生产模式的 HTTP 首页及 404 |
| `S0 Compose` | 1.0 正式契约、隔离容器启动、Alembic、真实 PostgreSQL 与 S3、认证拒绝、持久化、回环暴露与 Worker 停止 |

三个检查在每个 PR 上运行，任一步失败会使对应检查失败。既有 Contract validation 工作流继续独立检查设计与契约变更。后续新增单元或架构测试加入现有目录，PostgreSQL/S3 集成测试放入 `tests/integration` 并随 Compose 运行。仿真、浏览器交互和后续故障注入套件由对应 DEV 在落地首个真实测试时接入 CI，并声明数据、隔离和运行依赖。

仓库负责人配置 main 保护及必要检查，启用 PR 和独立人工批准，提交变更后重新审查，禁止直接推送、强推和删除。保护未启用期间，由负责人逐项核对候选 PR 当前提交的三个检查以及适用的 Contract validation。出现失败、待运行、缺失检查或未解决审阅意见时，负责人暂停合并。

代码检查覆盖静态导入边界（INV-001），Compose 对应 SEQ-01 的 S0 进程与存储阶段及 INV-033 的默认配置，PR 人工审阅和 CI 对应 INV-034 与 F-20/F-21/F-24。S1 的权威状态、并发事务和恢复，以及后续真实接入、业务权限与科研验收由对应任务验证。
