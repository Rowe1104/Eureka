# WP-00 基线与 PostgreSQL 实测

基线为 `42019d9bdfcd296090a11c340976cb42b09ea8ce`。该 main 提交的 [validate 检查](https://github.com/Rowe1104/Eureka/actions/runs/47743144622/job/146378780523) 通过。只读查询 `gh api repos/Rowe1104/Eureka/rules/branches/main` 返回规则集 28802040，要求最新合并候选的 S0 Python、S0 Web、S0 Compose 和审查线程解决。保留这三个检查名称。聚合 Gate 成为必需检查须由负责人另行决定。

|历史运行|实际结果|
|---|---|
|[#58 初次 Compose](https://github.com/Rowe1104/Eureka/actions/runs/47672340580/job/146154208088)|4 核，write 阶段 11 个共享栈用例、237 个隔离用例、6 个 worker，245/248 通过，3 项失败，出现 PostgreSQL shared memory 耗尽。该次无锁采样，无法重建精确耗尽时刻。|
|[#58 第二次 Compose](https://github.com/Rowe1104/Eureka/actions/runs/47672340580/job/146294982514)|同一源提交重跑通过，耗时 21 分 11 秒。|
|[#61 初次 Compose](https://github.com/Rowe1104/Eureka/actions/runs/47746291319/job/146388736587)|源 `b6dc27c4f0ef103fcb064650d18fe41369378762`，基线如上，实测候选 `6fbd139ec3c11673ed6cc3cbb71ead06c7cdc421`。13 分 43 秒后，线程内并发迁移失败，创建 policy_version 时 project 表缺失。|

## 定向复验

在独立 WSL Docker 内部网络上运行固定版本 PostgreSQL 16.16 与项目 verify 镜像。PostgreSQL 容器内存上限 3 GiB，数据目录为独立 tmpfs，测试结束时容器使用 191.2 MiB。锁参数 64、连接上限 100、预备事务 0、shared_buffers 16384 个 8 KiB 页。命令为 `python tools/measure_pg_locks.py --workers N --iterations 3`，依次取以下四个 N。每个 worker 在独立进程内对新建数据库升级到 head。

|并发|锁行峰值|单个后端锁行峰值|连接峰值|样本数|秒|
|---:|---:|---:|---:|---:|---:|
|1|1837|1832|3|44|2.235|
|2|3671|1833|5|43|2.178|
|3|5502|1881|7|41|2.073|
|4|6868|1897|9|43|2.192|

四组均通过，指定不存在的迁移版本均触发预期 Alembic 错误。实库查询 `pg_roles` 和 `pg_database` 中以 `eureka_` 开头的名字，各剩余 0 个。另一次四路两轮取得 37 个样本，峰值 6693 行。

## 候选验证映射

当前 Draft/Ready 事件、提前验证标签和手动入口见[开发指南](development.md#pr-的验证范围)。下列运行是历史候选证据。当前 PR 核对 Draft 显式云审请求和最终业务 head 的完成回执、线程全解，再核对随后同一候选的 Ready 事件、源、基线、实测合并候选、run/attempt 和三阶段实跑要求。

在候选 `590fa64d77e221609d05da53a6b0ec8a948476c1` 的实际 JUnit 中，五组 L1 分别通过 102、20、59、55、7 个用例，合计 243 个 nodeid 均出现在 write 的 248 个用例中。另五个是系统栈专属用例。判断等价还要核对环境、阶段和依赖：[实际运行](https://github.com/Rowe1104/Eureka/actions/runs/47752552089)。

L2 write 仅在独立数据库分组中复用已审阅的组件函数。有匹配本次源、基线、合并候选和事件的成功组件回执，且同一参数化 nodeid 的 JUnit 记录通过时，才记入 `write/summary.json` 的 `credited`。其余用例在 L2 实际执行；跨栈、迁移、恢复、进程重启及三阶段的真实服务检查保留。`node_outcomes` 记录本次 pytest 的实际结果。缺少可复用用例回执时回到本地执行，候选不一致或必需组件失败则阻断门禁。

科研验收保留研究循环、方法试点、失败可见性三个原入口及其内部场景。纯 Studio 样式变更保留正常宿主三阶段与浏览器验收，专用科研 harness 按所用入口执行，混合改动取依赖并集，共享运行时与未识别路径运行全套。计划和 L2 诊断中的 `compose-inputs.json` 记录每项选择与原因。新函数默认在 L2 执行。带 `release-candidate` 标签的 PR 和标准手动候选始终运行全量。只有专用冻结对照分支允许用已有提交的实际 Git diff 重放影响计划，记录双方提交，工作流事件为手动。

每次 PR 由 Engineering quality 在实际 checkout 上校验合并候选的两个父提交。计划写入 `plan-<candidate>-<attempt>` 工件。每个适用 job 从自己的 checkout 签出信息生成通过回执；不适用项由分类器写明理由。Gate 同时核对执行回执及 Actions job 的终态。手动验证运行完整范围，记录所选提交和第一父提交。

|层级|入口与证据|
|---|---|
|L0|validate 运行契约和文档链接检查；S0 Python 运行格式、Lint、mypy、unit、architecture、发行包构建；S0 Web 运行格式、Lint、类型检查、构建及 Web 入口测试。|
|L1|[主组映射](../tools/ci_groups.py) 将每个集成文件分配给唯一主组。每个适用组件在独立 Compose 项目内运行 PostgreSQL、S3 和 verify。命令示例为 `EUREKA_CI_DIAGNOSTICS=/tmp/wp00-web bash tools/ci_component.sh l1-web-workspace`。|
|L2|两个 ubuntu-24.04 runner 签出同一候选。`bash tools/check_compose.sh science` 执行 M2 五种场景、方法试点和三种可见性场景。`bash tools/check_compose.sh phases` 依次执行 write、empty、persisted，保留四路 PostgreSQL 锁采样、M1/M4 私有宿主及回退验收。S0 Compose 核对两份回执的候选、源、基线及事件；docs-only 由计划记录系统验收不适用。|
|L3|通过 `bash tools/ci_component.sh l3-scientific-validation` 执行现有 ABCD 四类、正常和重连两种条件下的确定性合成盲测。隐藏科研基准为 NOT_IMPLEMENTED，由 WP-02/03 交付。|
|L4|在 main 手动运行 Engineering quality 并选择 bounded_synthetic，以该 SHA、冻结的协议和合成数据运行既有 M2 五种有界场景，记录协议摘要与结果。真实模型预算 0。|

每个 L1/L2 诊断工件保存 14 天，附实际容器/镜像 ID、CPU、内存、数据库参数与锁统计、清理退出码及适用的 JUnit。对外保留测试名、计数、耗时和结果，剥离 SQL、异常正文、标准输出和凭据。首次失败保留原 attempt；先定位原因，只有可解释的瞬时基础设施故障才重跑一次完整工作流，以便所有回执属于同一 attempt。回退本次编排可恢复旧的三个工作流和入口。main 的 required checks 配置由负责人单独维护。

并发升级会叠加各数据库的锁需求。以实测单后端峰值向上取整至每 worker 2000 行，在默认名义预算 6400 的 65% 内选择最多两个常规 shard，同时受可用内存和 CPU 限制。隔离备份恢复用例另行串行执行。四路迁移保留为独立压力回归。此处 `pg_locks` 行数包括 fast-path、同一对象的多个持有者等，它与共享锁表已用槽位没有一一对应关系。所有测量沿用原 PostgreSQL 参数。GitHub 合并候选的完整 Compose 结果以对应 Actions 为准。

## #68 完整 Compose 耗时核对

候选 `9843014b1cca874c110e92efd29863c03bc50886` 的 CI 编排和镜像输入改变，严格回退执行完整三阶段和全部科研场景。以下为两台独立 runner 的单次实测；两个 job 同时运行。[运行 47779298207](https://github.com/Rowe1104/Eureka/actions/runs/47779298207)

|phases 的时间段|实际工作与保留依据|
|---|---|
|构建 37 秒|正常宿主、Web、verify 镜像各构建一次。开发栈及私有 M1/M4 栈复用本 runner 的同一组镜像。|
|write 406 秒|从 test 栈启动计到 write 用例完成。含网络绑定、Studio 样式、镜像内契约、Alembic head、四路 PG 锁压力和停止 recovery。pytest 占 360.81 秒：11 个栈用例串行 7.78 秒，233 个隔离用例并行分为 117/116 个，各 289.50/289.33 秒；5 个锁密集用例另行串行 60.15 秒。其余约 45 秒含启动与各项前置检查。|
|empty 43 秒、persisted 41 秒|各实跑 11 个依赖栈状态的用例，已按计划跳过各 238 个隔离用例。前者检验独立开发卷，后者在同一 test 卷上重建容器后检验数据、权限及恢复事实。|
|私有 M1/M4 149 秒|write 完成后启动，和上述两个阶段重叠 84 秒，最后等候 65 秒。覆盖空库引导、TLS 登录、真实申领与 S3 提交、撤销、同卷重启、退役和成对恢复。write 中另有 5 个 `test_private_methods.py` 参数用例，使用隔离数据库；私有宿主、网络和重启由 M1/M4 单独验证。|

本次 write 实跑 249/249，L1 抵扣为 0。将五组 L1 的成功回执和节点标识与 write 对账，kernel/agent/research/storage/web 分别重合 102/59/55/20/8 个，另有 L3 的 8 个已在 research 组内。运行入口、栈阶段和持久化前提影响等价性。按当前已审的隔离用例白名单重新匹配，仅有 45/33/7/0/7 个可在允许抵扣的路径复用。这 92 个在 write 两个分片各占 46 个，JUnit 分别累计 77.86/77.65 秒。严格回退通过 `full_reason` 禁用抵扣；若以后希望在全量候选使用这 92 份回执，须另行决定完整执行的验收口径。以上秒数未计入已实现节省。[phases 日志和逐项 JUnit](https://github.com/Rowe1104/Eureka/actions/runs/47779298207/job/146495567508)

science job 为 652 秒，其中构建窗口 25 秒，九个场景顺序运行合计 605 秒，余下约 22 秒为 checkout、工件和收尾等。下表按日志时间戳从场景开始或上个场景清理结束，计到本场景清理结束。每个场景使用新的 Compose project、PostgreSQL、S3、deny-vault 与独立卷。[science 日志](https://github.com/Rowe1104/Eureka/actions/runs/47779298207/job/146495567486)

|场景|实测秒|当前完整候选验证的事实|
|---|---:|---|
|M2 normal|139.2|引导幂等与错误配置拒绝、执行器和对象服务中断、UNKNOWN 结算、重放及静默窗口；Studio 使用本场景的真实结果验证来源与撤销。|
|M2 null|20.3|弱结果进入观察状态，无确认单位。|
|M2 missing|76.3|缺少方法时保留缺口，拒绝未开放的提案入口；投影重放和同卷重启后仍是原缺口。|
|M2 budget|38.3|有限预算耗尽后阻止后续选择。|
|M2 stop|28.4|暂停后无新 Run，恢复较旧主库时拒绝与独立 deny-vault 不一致的状态。|
|M6 method pilot|135.6|真实方法准入、批准、执行中撤销、回执重放和同卷重启。Studio 复用该试点原有 S3 证据及卷验证读者撤销。|
|visibility complete|67.5|128 次动作、64 对工程配对，检验冻结快照、原分析及重算。|
|visibility timeout|70.5|单臂超时后保留 127 次动作、63 对配对，验证受限失败知识、分母及结算。|
|visibility failed|28.8|有未分配槽位时令 Run 到期，保留冻结分母并校验重放。|

本次仅移除无消费者的镜像构建和冗余 verify 容器启动。science 复用本 runner 的 runtime，study/method 另用 Web；verify 仍由 phases 构建并运行。契约与 Alembic head 在同一 verify 容器中依次执行，任一步失败立即退出。锁压力探针继续单独挂载诊断目录。九个场景的服务、引导、断言和重启保持独立；共享可写卷会改变初始条件。将任何场景移到发布时运行，或更改完整候选的 L1 抵扣策略，均需独立批准。

## 严格候选的并行执行

在 `c15b0c4` 最近 45 个第一父提交上回放各自的实际变更路径，39 个选中严格 L2，其中包含 `src/` 或 `apps/web/` 的 26 个全部选中严格 L2。#54 的研究历史页面、工作台导航和后端集成测试是业务对照。#69 的[完整基准](https://github.com/Rowe1104/Eureka/actions/runs/47782756586)首次排队 4 秒，两个 L2 job 从第 151 秒才开始，创建至 Gate 为 944 秒，累计 runner 2132 秒，逐 job 取整 43 分钟。

严格并行模式在 plan 完成后启动八个标准 Linux runner。stack 保留共享栈 write、独立开发卷 empty、原卷重建 persisted、锁压力、Worker 退出及私有 M1/M4。三个 write runner 各自启动同配置的完整测试栈、停止 recovery，仅认领 pytest 已证明使用隔离数据库的用例。前两组各承担五分之二的普通隔离用例，第三组承担余下五分之一并串行运行备份恢复。每组重新收集完整 node ID，S0 Compose 对照四份完整集合的 SHA-256 摘要核对实际通过节点的并集，拒绝抵扣、遗漏、重叠及非通过结果。允许 L1 抵扣的候选仍等对应组件回执。手动 serial 保留原执行入口。

四个科研 runner 各自构建本候选的 runtime 和 Web，顺序运行分给本机的两至三个原场景。每个场景仍新建并清理独立私有栈。与 #69 的两台 L2 runner 相比，额外六台各自承担 checkout、构建、服务准备和工件开销。按工作流创建到 Gate 完成计时，另列首次排队、全部实际 job 运行秒数之和及逐 job 向上取整的分钟之和。回退为 revert 本项编排提交，无数据迁移。
