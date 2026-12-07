# WP-00 验收记录

本记录覆盖工程验证。开发基线、main 的保护规则、#58 首败及本地 PostgreSQL 参数见[基线与测试映射](wp00-ci-baseline.md)。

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

### 普通文档

普通文档变更的源为 `f57fd185f19ce51aca744dd0d3baf47046e3bba2`，基线为 `fe76be0cae99f3abac3386aff15bf67e95d44dba`，候选为 `24129f0177282170c8fe8e6fefa3ffa5e3d7ba80`。Gate 通过，回执将五组 L1、L2、L3 逐项标为 `docs_only_change`，L4 标为 `manual_or_scheduled_only`。[文档候选回执与运行](https://github.com/Rowe1104/Eureka/actions/runs/47755374540)

## 手动有界合成验证

main 首次执行 `gh workflow run quality.yml --ref main -f bounded_synthetic=true` 时，L4 对不存在的 JSON 路径取摘要而退出，五个场景均未启动。实际登记的输入为两份 `.md.frozen` 文件。修复及缺失输入回归见 [PR #65](https://github.com/Rowe1104/Eureka/pull/65)，首次失败的运行保留。[首次失败](https://github.com/Rowe1104/Eureka/actions/runs/47754934505/job/146416072653)


## Compose 并行对照

冻结候选 `1f1047ed463090abfc751e4152c5d7b6feeca3be` 的两次运行使用相同业务代码、协议、场景、Actions 工作流与 runner 规格。命令为 `gh workflow run quality.yml --ref Rowe1104/wp00-benchmark-1f1047ed46 -f bounded_synthetic=false -f compose_mode=MODE`。两次均通过，实际 Compose runner 为 ubuntu-24.04、4 vCPU、约 15.3 GiB。

|MODE|工作流创建至 Gate 结束（UTC）|墙钟|全部实际 job 的 runner 时间总和|
|---|---|---:|---:|
|[serial](https://github.com/Rowe1104/Eureka/actions/runs/47754848623)|05:14:54 至 05:32:08|17分14秒|29分46秒|
|[parallel](https://github.com/Rowe1104/Eureka/actions/runs/47756916872)|05:31:25 至 05:43:39|12分14秒|30分19秒|

两次均为 2026-12-07。墙钟缩短 5 分钟（29.0%），累计 runner 增加 33 秒（1.85%）。以 `gh run view RUN --json createdAt,jobs` 读取各 job 的 startedAt 和 completedAt 并逐个相减求和；若每个 job 分别向上取整，两次为 37、38 分钟。并行时科研 runner 用时 10分59秒，三阶段 runner 用时 6分49秒。两次均完成 M2 五类、方法试点、读者撤销、可见性三类、四路 PG 压测、M1/M4 以及 write 248/248、empty 与 persisted 各 11/11，最终清理通过。#64 初次串行测试暴露 M4 动态卷残留，已按项目标签及完整卷名回收并验证外部对照卷仍存在。[原失败](https://github.com/Rowe1104/Eureka/actions/runs/47754237493)

## 私有 Studio

首次可用预览使用 [#63 的成功 Gate](https://github.com/Rowe1104/Eureka/actions/runs/47753446322)。源为 `f0cc701899922038c1a9f96509c75931cd5925ba`，基线为 `c7b046783e03b3d211090f63b0a5e303d8dabfbd`，实测候选为 `8ba0f9ab49417f7619a7997b48e27d507787d832`。首次启动时非 root 容器用户看不到归档内的迁移目录，部署失败并清理了失败实例；修复操作者工具的目录权限和构建上下文传输方式后，用同一 Gate、同一个候选归档重新构建。修复后的操作者在启动前以运行镜像的默认用户核验 Alembic heads。

WSL Ubuntu-24.04 在本机执行 `python3 tools/private_preview.py sync --pr 63 --run 47753446322 --port 3000`。Windows Chrome 158.0.8127.108 通过私有访问码进入 `http://127.0.0.1:3000/studio`，打开 Operations overview。浏览器将页面显示与后端实际响应对账，合成项目 `7ff24d9e-9b5d-5135-9ff3-f299169bedbd`、投影 `task-events:2/2`、就绪数 1、迁移头 `m018_executor_controls`、ARP 1.0.0 均匹配。退出及刷新后再次要求登录，错误访问码被拒绝。PR 更新后旧实例的授权读模型将状态标为 stale，项目和原候选保持可读。

![首个已验证合成候选的真实 Studio 运行看板](evidence/wp00/preview-8ba0f9ab.png)

截图 SHA-256 为 `22b16587439f69ed4924a50bcc7bc90bede7e03d411f0661f8d84f195d877f8c`。验收使用本机 Chromium 自动化、真实浏览器和私有正常后端。真实 Research、生产与真实模型调用均未运行。
