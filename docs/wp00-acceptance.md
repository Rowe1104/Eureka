# WP-00 验收记录

本记录覆盖工程验证。开发基线、main 的保护规则、#58 首败及本地 PostgreSQL 参数见[基线与测试映射](wp00-ci-baseline.md)。

## 第 10 节交付对照

|交付项|可复核入口|
|---|---|
|1. 已有 jobs 与测试组|[初始检查与映射](wp00-ci-baseline.md)、[单一主组表](../tools/ci_groups.py)|
|2. L0～L4 与影响范围|[Engineering quality](https://github.com/Rowe1104/Eureka/blob/866a078e86d94deed4cd042d9c9a59299f614e34/.github/workflows/quality.yml)、[候选分类](../tools/change_impact.py)、[科研场景依赖](https://github.com/Rowe1104/Eureka/blob/866a078e86d94deed4cd042d9c9a59299f614e34/tools/compose_impact.py)|
|3. PG 锁与并发|本文 PostgreSQL 实测，基线报告的 1～4 worker 峰值与数据库清理对账。|
|4. 可独立运行的 L1/L2|[单组入口](https://github.com/Rowe1104/Eureka/blob/866a078e86d94deed4cd042d9c9a59299f614e34/tools/ci_component.sh)、[完整系统入口](https://github.com/Rowe1104/Eureka/blob/866a078e86d94deed4cd042d9c9a59299f614e34/tools/check_compose.sh)；本文两组冻结对照。|
|5. 同候选 Gate|[聚合判定](../tools/quality_gate.py)、本文普通文档、失败传播及真实合并候选回执。|
|6. 脱敏失败诊断|[运行环境证据](https://github.com/Rowe1104/Eureka/blob/866a078e86d94deed4cd042d9c9a59299f614e34/tools/ci_stack_evidence.sh)、[阶段诊断](https://github.com/Rowe1104/Eureka/blob/866a078e86d94deed4cd042d9c9a59299f614e34/tools/ci_stage.py)，基线报告列出保留范围与期限。|
|7. 三环境及运维|[启动、更新、停机、回退与清理命令](development.md)，本文记录真实隔离、回退、中断恢复及预览关闭核验。|
|8. 私有 Studio|本文 Development 及三个实际候选的后端、浏览器、截图、SHA 和合成标记。|
|9. 开发文档|[仓库入口](../README.md)、[Agent 规则](../AGENTS.md)、[文档索引](README.md)、[开发计划](03-无人值守开发计划.md)、[运行手册](development.md)、[审查指南](code-review.md)。|
|10. 风险和回退|本文末节列明已测范围、未运行资源和回退方式。|

#66 候选 `0950184283ef1d03836602f378ba5c24e17d179f` 的 phases 检查发现，仓库 checkout 中有效的 workflow 相对链接在精简 verify 镜像中不存在。上表改用已核验 Git 对象的固定提交链接指向镜像外的工作流及主机脚本。执行 `docker build --target verify -t eureka-wp00-ec6509-doc-verification .` 和 `docker run --rm --network none eureka-wp00-ec6509-doc-verification python tools/check_contracts.py`，镜像内 457 个本地链接和契约检查通过。[初次失败](https://github.com/Rowe1104/Eureka/actions/runs/47768586540/job/146460415157)

## PostgreSQL 与完整 Compose

[PR #61](https://github.com/Rowe1104/Eureka/pull/61) 的源为 `026ff25e1f98653c6cdfb5de21c4eba38cdbc042`，基线为 `42019d9bdfcd296090a11c340976cb42b09ea8ce`，Actions 实际 checkout 为 `9a153fcfe7f4add65bdf9edd73382b16cedbc311`。合并到 main 的 `3a25e5896ca512d781dbba74dc9de84181ce5bc7` 文件树与候选一致。

|实际命令|结果|
|---|---|
|`bash tools/check_compose.sh`|4 核 Ubuntu runner，脚本 1204 秒。write 完成 248/248，其中 232 个用例分两个 worker，5 个锁密集用例串行。empty、persisted 各完成 11/11 个适用用例。|
|`python tools/measure_pg_locks.py --workers 4 --iterations 2`|118 个样本，锁行总峰值 6970，单后端峰值 1900，连接峰值 9。|
|`python tools/run_integration.py tests/integration` 的 write 阶段|PostgreSQL 16.16，锁参数 64、最大连接 100。整组总峰值 5323 行，单后端峰值 5318 行，活动连接峰值 9。|

锁行读数来自 `pg_locks`。四路压力测试和包含备份恢复的整组运行具有不同的工作负载。[完整运行及原始日志](https://github.com/Rowe1104/Eureka/actions/runs/47749867547/job/146400089885)

## 同候选门禁

[PR #62](https://github.com/Rowe1104/Eureka/pull/62) 以 `3a25e5896ca512d781dbba74dc9de84181ce5bc7` 为基线，源为 `c7b046783e03b3d211090f63b0a5e303d8dabfbd`，合并候选为 `590fa64d77e221609d05da53a6b0ec8a948476c1`。合入 main 的 `fe76be0cae99f3abac3386aff15bf67e95d44dba` 文件树与候选一致。

`gh run download 47752552089 --name verdict-590fa64d77e221609d05da53a6b0ec8a948476c1-1` 取得通过回执。源、基线、候选与上述 SHA 一致，`passed=true`、`head_only=false`。L0 三项、L1 五组、L2 完整 Compose（16 分 47 秒）、L3 确定性回归均通过，手动 main 专用的 L4 在本次 PR 记录为不适用。源提交的 GitHub Codex 复审完成，三个修复线程已解决。[候选运行](https://github.com/Rowe1104/Eureka/actions/runs/47752552089)

### 变更触发与失败传播

在 #64 已合主干 `65a9df370e6b33f28433b1bfe450ab412808aeea` 的实现上执行 `python -m pytest -q -p no:cacheprovider tests/unit/test_change_impact.py tests/unit/test_quality_gate.py tests/unit/test_ci_cleanup.py tests/unit/test_ci_stage.py`，34 项通过。下表对应分类器输入和真实 Gate 聚合函数的故障注入。[分类器用例](../tests/unit/test_change_impact.py) · [门禁用例](../tests/unit/test_quality_gate.py)

|输入或故障|实测预期|
|---|---|
|普通 Markdown、契约目录中的 README、Schema、冻结协议|普通文档显式跳过重型组，契约或冻结输入触发适用验证。|
|DARE、迁移、科研提案、Web 入口|分别选中内核权限、存储恢复、科研证据、Web 主组，保留对应 L2 与适用 L3。|
|未注册路径、diff 错误或空、身份缺失|范围不明时退回全套，缺少候选身份时拒绝生成可通过的计划。|
|必需 job 未产生、跳过、取消、超时、失败|Gate 失败；Actions 的 `needs.*.result` 与预期不符时，成功工件也无法通过 Gate。|
|回执错 SHA、head-only、源伪装合并候选、组缺失/重复/未知|Gate 拒绝候选。|

### 普通文档

普通文档变更的源为 `f57fd185f19ce51aca744dd0d3baf47046e3bba2`，基线为 `fe76be0cae99f3abac3386aff15bf67e95d44dba`，候选为 `24129f0177282170c8fe8e6fefa3ffa5e3d7ba80`。Gate 通过，回执将五组 L1、L2、L3 逐项标为 `docs_only_change`，L4 标为 `manual_or_scheduled_only`。[文档候选回执与运行](https://github.com/Rowe1104/Eureka/actions/runs/47755374540)

## 手动有界合成验证

main 首次执行 `gh workflow run quality.yml --ref main -f bounded_synthetic=true` 时，L4 对不存在的 JSON 路径取摘要而退出，五个场景均未启动。实际登记的输入为两份 `.md.frozen` 文件。修复及缺失输入回归见 [PR #65](https://github.com/Rowe1104/Eureka/pull/65)，首次失败的运行保留。[首次失败](https://github.com/Rowe1104/Eureka/actions/runs/47754934505/job/146416072653)

同一命令在 main `82c0ef5a52c72727e49325e3b5a00341ae80bd46` 执行成功。L4 于 2026-12-07 05:39:48 至 05:46:19 UTC 运行，模型预算为 0，退出码为 0；最终 Gate 通过。以下数据来自上传的 `scenarios.txt` 和 `study.json`。[主干有界运行](https://github.com/Rowe1104/Eureka/actions/runs/47757904342/job/146425458798)

|合成场景|自动后继|可追溯完成任务|重启|
|---|---:|---:|---:|
|normal|2/2|3/3|1|
|null|0/0|1/1|0|
|missing|0/0|1/1|0|
|budget|1/1|2/2|0|
|stop|0/0|0/0|0|

五项的误升级均为 0/1，人工指定下一任务均为 0。失败记录可见性协议 1.0.0 的 SHA-256 为 `837c7525a717d521e4b183f17ea1ce33b05caa02170f230d1315fc5001a0d948`，合成提案质量协议 1.0.0 的 SHA-256 为 `6fb092fca2cda86f0efa7562ccf89371449bb20c39970a2706f7b0e0e0cce129`。


## Compose 并行对照

冻结候选 `1f1047ed463090abfc751e4152c5d7b6feeca3be` 的两次运行使用相同业务代码、协议、场景、Actions 工作流与 runner 规格。命令为 `gh workflow run quality.yml --ref Rowe1104/wp00-benchmark-1f1047ed46 -f bounded_synthetic=false -f compose_mode=MODE`。两次均通过，实际 Compose runner 为 ubuntu-24.04、4 vCPU、约 15.3 GiB。

|MODE|工作流创建至 Gate 结束（UTC）|墙钟|全部实际 job 的 runner 时间总和|
|---|---|---:|---:|
|[serial](https://github.com/Rowe1104/Eureka/actions/runs/47754848623)|05:14:54 至 05:32:08|17分14秒|29分46秒|
|[parallel](https://github.com/Rowe1104/Eureka/actions/runs/47756916872)|05:31:25 至 05:43:39|12分14秒|30分19秒|

两次均为 2026-12-07。墙钟缩短 5 分钟（29.0%），累计 runner 增加 33 秒（1.85%）。以 `gh run view RUN --json createdAt,jobs` 读取各 job 的 startedAt 和 completedAt 并逐个相减求和；若每个 job 分别向上取整，两次为 37、38 分钟。并行时科研 runner 用时 10分59秒，三阶段 runner 用时 6分49秒。两次均完成 M2 五类、方法试点、读者撤销、可见性三类、四路 PG 压测、M1/M4 以及 write 248/248、empty 与 persisted 各 11/11，最终清理通过。#64 初次串行测试暴露 M4 动态卷残留，已按项目标签及完整卷名回收并验证外部对照卷仍存在。[原失败](https://github.com/Rowe1104/Eureka/actions/runs/47754237493)

## 同候选组件覆盖与科研场景对照

两次运行均使用专用分支 `Rowe1104/wp00-benchmark-impact-18f8159c` 上的 `acba33596602fa25cb4f706a9bf0f270ab5f86a0`，相对 `18f8159cd45cb77da947377b3f77068062248633` 仅增加一行 CSS 注释。命令为 `gh workflow run quality.yml --ref Rowe1104/wp00-benchmark-impact-18f8159c -f compose_mode=parallel -f bounded_synthetic=false`，精简路径另加 `-f comparison_change=acba33596602fa25cb4f706a9bf0f270ab5f86a0`。对照分支固定在首个实现，后续审查增加了共享依赖和覆盖对账的拒绝条件。两次运行均为 ubuntu-24.04、4 vCPU，Compose runner 内存约 15.3～15.6 GiB，实际同时存在的两个 runner 分别计时。

|路径|触发至 Gate（UTC）|墙钟|累计 runner|write 实际通过 + 同候选 L1 已通过|empty / persisted|
|---|---|---:|---:|---:|---:|
|[全量](https://github.com/Rowe1104/Eureka/actions/runs/47758966924)|05:48:04 至 06:01:51|13分47秒|30分55秒|248 + 0|11 / 11|
|[纯展示](https://github.com/Rowe1104/Eureka/actions/runs/47757908059)|05:39:28 至 05:47:56|8分28秒|10分05秒|241 + 7|11 / 11|

2026-12-07 的这组对照中，墙钟缩短 5分19秒（38.6%），累计 runner 减少 20分50秒（67.4%）；每项 job 向上取整后分别为 38、15 分钟。两次均保留四路锁压测、真实服务、重启、隔离、迁移、M1/M4 及三阶段收尾。全量保留 study、method、visibility 和全部 L1、L3，选择原因为 `release_or_manual_validation`。纯展示与三个科研场景均无依赖，三个跳过理由均为 `no_dependency_in_diff`；实际只抵扣 Web 主组成功 JUnit 中的 7 个精确 nodeid，其中 2 个为不同参数。每个 nodeid 的组、完整参数名及 L2 结果见阶段工件的 `write/summary.json`，两次覆盖均对账到 248。

定向测试覆盖可见性检查、科研与 CSS 混合、跨脚本传递依赖、共享运行时、未知路径和发布全量。用精简运行实际 Web 工件的副本注入错误候选 SHA，最新实现拒绝抵扣并写出 `passed=false, reason=component_coverage_unverified, error_type=ValueError`。此故障在本地回放；上表两次 GitHub Actions 均实际通过。

## 私有 Studio

首次可用预览使用 [#63 的成功 Gate](https://github.com/Rowe1104/Eureka/actions/runs/47753446322)。源为 `f0cc701899922038c1a9f96509c75931cd5925ba`，基线为 `c7b046783e03b3d211090f63b0a5e303d8dabfbd`，实测候选为 `8ba0f9ab49417f7619a7997b48e27d507787d832`。首次启动时非 root 容器用户看不到归档内的迁移目录，部署失败并清理了失败实例；修复操作者工具的目录权限和构建上下文传输方式后，用同一 Gate、同一个候选归档重新构建。修复后的操作者在启动前以运行镜像的默认用户核验 Alembic heads。

WSL Ubuntu-24.04 在本机执行 `python3 tools/private_preview.py sync --pr 63 --run 47753446322 --port 3000`。Windows Chrome 158.0.8127.108 通过私有访问码进入 `http://127.0.0.1:3000/studio`，打开 Operations overview。浏览器将页面显示与后端实际响应对账，合成项目 `7ff24d9e-9b5d-5135-9ff3-f299169bedbd`、投影 `task-events:2/2`、就绪数 1、迁移头 `m018_executor_controls`、ARP 1.0.0 均匹配。退出及刷新后再次要求登录，错误访问码被拒绝。PR 更新后旧实例的授权读模型将状态标为 stale，项目和原候选保持可读。

![首个已验证合成候选的真实 Studio 运行看板](evidence/wp00/preview-8ba0f9ab.png)

同机的隔离 Development 合成实例也通过 Chrome 登录和 Operations 验收。其项目为 `c4648c8a-927c-5a4c-a355-2c448340c191`，投影 `task-events:2/2`、就绪数 1，后端 `preview=null`；退出、刷新及无效访问码拒绝均通过。

截图 SHA-256 为 `22b16587439f69ed4924a50bcc7bc90bede7e03d411f0661f8d84f195d877f8c`。验收使用本机 Chromium 自动化、真实浏览器和私有正常后端。真实 Research、生产与真实模型调用均未运行。

### 第二版、会话内更新与回退

2026-12-07，#63 源 `660b96a71e9a8bf3d24e14427fc689b138ee3e89`、基线 `65a9df370e6b33f28433b1bfe450ab412808aeea`、候选 `941c059b6ea46e2fafa57511c4b13a02762ce15f`。第一次运行的 agent 组在拉取固定 uv 镜像时，runner 的 GHCR DNS 请求超时。保留首败后，以同 SHA 完整重跑，14 项检查通过，聚合回执 `passed=true`、`head_only=false`。以旧版 run 代替当前 Gate 的本机负例退出 1，活动实例指针未变。[首败日志](https://github.com/Rowe1104/Eureka/actions/runs/47759751206/job/146431512317) · [第二次 Gate](https://github.com/Rowe1104/Eureka/actions/runs/47759751206/attempts/2)

在已启动的私有主机执行 `python3 tools/private_preview.py watch --pr 63`。Docker 默认地址池耗尽，首次创建第二个实例的 storage 网络失败，部署器清理失败实例并保留首版。随后在同一宿主上用 `EUREKA_PREVIEW_IPV4_POOL=10.217.0.0/16` 启动修复后的操作者。watch 核验同一候选的归档和 Gate 后自动部署，为第二版的五个既有网络分别分配 /27，实际候选字节、运行时镜像绑定及原服务隔离规则均保留。

Windows Chrome 158.0.8127.108 登录第二版并打开 Operations。就绪数 1，投影 `task-events:2/2`，项目 `b39ef6bd-77e4-5105-ae1b-4188eb344089`；迁移头 `m018_executor_controls`，协议 ARP 1.0.0。运行镜像为 `sha256:d77ffcd650cfbf1ca5ba5608a437634bba674fd3d18867d031e6532c64238934`，Web 镜像为 `sha256:d345b14225a65ca8d741b1518f21360d3fd29e5786efc4c30d413541bea7b563`。浏览器命令为 `python3 tools/private_preview.py code --pr 63 | node tools/check_studio_browser.mjs http://127.0.0.1:3000/studio "$OUT" "$CANDIDATE" --watch-stale`，访问码经标准输入传递。

#67 在 06:25:08 UTC 实际合并，main 前移至 `1afd3c6359214ed6e05e71a562f2e910367ddefa`。此时 GitHub PR 接口仍返回之前的 base 和候选，独立引用接口已返回新 main。操作者补上对实时分支引用的核对后执行 `python3 tools/private_preview.py status --pr 63`。原已登录标签页自动从 current 更新为 stale，其项目和候选 SHA 相同；浏览器随后注销、刷新并验证无效访问码被拒绝。此实测使用新版操作者以及第二版已验证的应用镜像。

|同一已登录页面|截图 SHA-256|
|---|---|
|[主干前移前的 current](evidence/wp00/preview-941c059b-current.png)|`1ea36794568f262e8618566fefca412363f262093794783388503d14acdb0912`|
|[主干前移后的 stale](evidence/wp00/preview-941c059b-stale.png)|`d83f135f162a119d21ea7b93406f3c989343870d569bef82545c338405b1ba19`|

执行 `python3 tools/private_preview.py check-isolation --pr 63`。第二版自己的 PostgreSQL 及对象存储均通过，首版身份访问第二版的数据库、S3 及浏览器均被拒绝，两个实例网络和卷各自独立。执行 `python3 tools/private_preview.py rollback --pr 63` 恢复首版的项目、候选和两份原镜像摘要；Chrome 实际重登录首版，确认原投影、就绪数和退出后拒绝访问。交换主、对照实例重复隔离演练，三个拒绝结果和两个隔离结果均通过。演练使用独立的临时合成环境，未读取真实 Research 数据或凭据。

### 中断后的恢复

在隔离合成实例上执行真实回退，在 `activate` 已停止第二版 Web、已写入 `switch.json` 后注入进程退出 73。Docker 回读 Web 为 exited。只重新启动 `python3 tools/private_preview.py watch --pr 63`，watch 在首次持锁时恢复原 Web 为 healthy、清除日志。授权页面读模型仍为第二版原项目、原候选、原镜像及 ready。针对“当前候选仍有效”和“GitHub 暂无候选”的两项回归在修复前均失败；修复后 16 项控制器用例和 10 项 Compose 影响用例通过。[返修和真实 Docker 恢复记录](https://github.com/Rowe1104/Eureka/pull/63#discussion_r4821717745)

### 不同 PR 争用地址池

两个独立合成 PR 状态目录在同一 Docker 守护进程上同时调用正常的 `configure_networks`，两者使用同一未占用 /23，构建期间都尚未创建服务网络。数据库子网分别为 `10.218.1.0/27` 和 `10.218.0.0/27`，其五个网络分别属于不同 /24。清理第一个 slot 后，第三个 slot 取得已释放的范围，第二个的预留仍存在。清理三份临时状态后，按各自所有者标签查询的预留卷均为 0。[真实 Docker 并发与清理回执](https://github.com/Rowe1104/Eureka/pull/63#discussion_r4821783244)

### 最终候选启停和浏览器

#63 最终基线为 `1afd3c6359214ed6e05e71a562f2e910367ddefa`，源为 `e45df56f96d0022bbc51dcd60549f14c629821d5`，实际合并候选为 `7b17805bf8ec9d9257ce47dc76b475e664cac650`。全 14 项检查通过，write 249/249，empty、persisted 各 11/11；最终回执 `passed=true`、`head_only=false`。GitHub Codex 对该源的复审完成且无新发现，六个历史线程已解决。[工程门禁](https://github.com/Rowe1104/Eureka/actions/runs/47765461279)

私有主机通过正常 watch 自动部署该候选，再执行 `python3 tools/private_preview.py stop --pr 63`，实查 Web 容器退出。执行 `python3 tools/private_preview.py sync --pr 63 --run 47765461279`，实查同一项目 `807d27b1-4dd5-57a3-b771-ac3aab69bf28` 和同一候选恢复 current/ready。重启前、后运行镜像均为 `sha256:271ac26db16b8703017ecc2388c35b178e95dafb60aadfcb541548aa37c9a85b`，Web 均为 `sha256:2b5e3ab9bb3bfad6a025bf70a06deca0b40ced34eff683bb10ad9cd700163321`。最终实例占用独立 /24，五个网络和一个宿主级地址预留由同一实例持有。

Chrome 158 实际登录，Operations 显示就绪 1、投影 `task-events:2/2`。页面上的候选、源、基线、迁移 `m018_executor_controls`、协议 ARP 1.0.0、镜像及 synthetic 类型与后端读模型一致。退出、刷新后要求重新登录，无效访问码被拒绝。[最终看板截图](evidence/wp00/preview-7b17805b.png)（SHA-256 `2ddc22b5b9a5b4faed31f86b306863952fa18cb5dd4acc2cb609487dc7c5edcd`）

### PR 关闭后的资源核对

2026-12-07 07:00:31 UTC，负责人合并 #63。主干提交 `866a078e86d94deed4cd042d9c9a59299f614e34` 的 Git 树为 `f75d604247a9401d378ff7ddf13d12730d505849`，与最终受测候选一致。正在运行的 watch 观察到实际关闭，自动清理本 PR 后正常退出，退出码 0。首版此前已在保留最近两版的轮换中回收。关闭后再次核对全部三个已部署实例。

|原 Compose 项目|容器|卷|网络|地址预留|运行/Web 镜像标签|
|---|---:|---:|---:|---:|---:|
|`eureka-preview-63-8ba0f9ab4941-c36334b3`|0|0|0|0|0 / 0|
|`eureka-preview-63-941c059b6ea4-810b4039`|0|0|0|0|0 / 0|
|`eureka-preview-63-7b17805bf8ec-6076c18d`|0|0|0|0|0 / 0|

核对命令为 `docker ps -aq --filter label=com.docker.compose.project=PROJECT`、对应的 `docker volume ls -q` 和 `docker network ls -q`，以及 `docker volume ls -q --filter label=eureka.preview.ipam-owner=PROJECT`、`docker image ls -q PROJECT-runtime:SHA` 和 Web 同名标签。私有状态目录无 `state.json`、`switch.json`、实例 ownership 文件或 `preview.env`。独立合成对照卷的标记文件在关闭前后 SHA-256 均为 `e92234300d162b3ee0ef4723bb56e44ccda6982819962ff2ad2a6418f0cee330`；确认保留后回收了此次演练创建的该对照卷。

## 适用范围与回退

- 私有 Studio 位于本机回环地址。操作者私有终端可用 `python3 tools/private_preview.py code --pr N` 取得访问码。新版本须由成功的同候选 Gate 启动；回退前停止 watch，再用 `rollback --pr N` 恢复对应实例的原项目、镜像和卷。宿主停机期间 watch 不运行，重启后可继续核对或清理已关闭 PR。
- CI 保留 `bash tools/check_compose.sh all` 全量入口。编排回退由负责人在独立 PR 恢复上一已验证版本并重跑原 required checks。main 现用保护规则保持原配置，正式切换 required checks 需另行授权。
- 测试及预览使用合成数据和本机私有基础设施。真实 Research、生产、付费模型、公开入口为 NOT RUN；受保护的隐藏机制基准为 NOT_IMPLEMENTED，归属 WP-02/03。以上运行没有启动 WP-01 或正式 DEV-028 L3/G0-D。
