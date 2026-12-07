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

并发升级会叠加各数据库的锁需求。以实测单后端峰值向上取整至每 worker 2000 行，在默认名义预算 6400 的 65% 内选择最多两个常规 shard，同时受可用内存和 CPU 限制。隔离备份恢复用例另行串行执行。四路迁移保留为独立压力回归。此处 `pg_locks` 行数包括 fast-path、同一对象的多个持有者等，它与共享锁表已用槽位没有一一对应关系。所有测量沿用原 PostgreSQL 参数。GitHub 合并候选的完整 Compose 结果以对应 Actions 为准。
