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
