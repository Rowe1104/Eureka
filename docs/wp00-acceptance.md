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

## 手动有界合成验证

main 首次执行 `gh workflow run quality.yml --ref main -f bounded_synthetic=true` 时，L4 对不存在的 JSON 路径取摘要而退出，五个场景均未启动。实际登记的输入为两份 `.md.frozen` 文件。修复及缺失输入回归见 [PR #65](https://github.com/Rowe1104/Eureka/pull/65)，首次失败的运行保留。[首次失败](https://github.com/Rowe1104/Eureka/actions/runs/47754934505/job/146416072653)
