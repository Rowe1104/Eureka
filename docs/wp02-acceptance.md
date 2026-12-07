# WP-02 私有合成发现验收

Item 116 对应[开发计划 §3、8、9](03-无人值守开发计划.md)和[科研规范 §3–5](02-无人值守科研架构.md)。原基线为 `09aec6c5`。沿用 [WP-01 的版本与权限契约](wp01-acceptance.md)及 DEV-009/012/015/016/025/027/028 的材料、科研、确认、主张、读取与恢复入口。

## 输入与判据

正常 Preview 使用两条公开合成观测。候选中的固定小程序对每个元素计 2，长度为 1 和 2 的输入分别产生 2 和 4。查询条件为输入 3。第一次发现须产生有可区分预测和反驳条件的候选。新命令重复研究须记录拒绝及已有研究原因。缺方法、费用未知分别须产生带重启条件的等待，实际费用分别为 0、未知。相同命令重放须返回相同精确版本，持久记录及来源内容保持一致。

每条实际假设版本均须保留问题、授权来源、竞争预测和独立审查记录。实验、科研代码快照或结论只在实际存在关联时登记。独立基准只接收评分方脱敏回执，列明运行范围、有效分母、缺失项和资源口径。真实模型和正式留出未授权。

## 私有操作者与浏览器步骤

部署及实库命令要求同时包含 #74、#75、#76 的已验证组合候选。#77 初始分支基线 `49f76303` 只含 #74、#76，提供验收工具。操作者在 Linux/WSL 核对私有宿主空间、当前 PR 和成功 Gate 的 base/source/tested SHA、run/attempt，并将精确 tested SHA 设为 `CANDIDATE`。首个可复验的组合见下文。取该提交自带的部署器，然后使用 #77 的包级对账工具。配置 `PR`、`RUN`、`PORT` 和本次输出目录 `OUT`。

```sh
umask 077
mkdir -p "$OUT"
OPERATOR="$OUT/private_preview.py"
git show "$CANDIDATE:tools/private_preview.py" > "$OPERATOR"
python3 "$OPERATOR" sync --pr "$PR" --run "$RUN" --work-package WP-02 --port "$PORT" > "$OUT/deployment.log"
python3 "$OPERATOR" discover --pr "$PR" > "$OUT/discover.json"
```

从本次部署回执和活动 slot 的 `owner.json` 取得 Compose 项目名 `STACK`。从 discover 回执取得 `PROJECT` 和 `CANDIDATE`。以下容器筛选必须唯一命中当前运行的 private-workspace。导出用 staff 的当前授权逐项核对 PG 版本和指定版本的 S3 字节。重放前后分别导出并比较完整 JSON。

```sh
CONTAINER=$(docker ps -q --filter "label=com.docker.compose.project=$STACK" --filter "label=com.docker.compose.service=private-workspace")
docker exec -i "$CONTAINER" python - "$PROJECT" "$CANDIDATE" < tools/export_discovery_preview.py > "$OUT/persistence.json"
python3 "$OPERATOR" discover --pr "$PR" > "$OUT/replay.json"
cmp "$OUT/discover.json" "$OUT/replay.json"
docker exec -i "$CONTAINER" python - "$PROJECT" "$CANDIDATE" < tools/export_discovery_preview.py > "$OUT/replayed-persistence.json"
cmp "$OUT/persistence.json" "$OUT/replayed-persistence.json"
python3 "$OPERATOR" code --pr "$PR" |
  python3 tools/check_discovery_preview.py --pr "$PR" --port "$PORT" --export "$OUT/persistence.json" --receipt "$OUT/discover.json"
```

在装有 Python Playwright 的浏览器宿主指定已安装的 Chromium 可执行文件。通过标准输入传入同一私有访问码。打开 Studio，登录后进入研究导航和目标，展开每页发现记录。按精确版本打开问题、上下文、假设、竞争解释和审查，核对每条来源的版本与摘要、实际费用、等待及重启条件。末尾退出、刷新并检验无效身份。截图和有序版本索引在 `browser.json` 所在目录。

```sh
python3 "$OPERATOR" code --pr "$PR" |
  python tools/check_discovery_browser.py --chromium "$CHROMIUM" --port "$PORT" \
    --export "$OUT/persistence.json" --receipt "$OUT/discover.json" --out "$OUT/browser"
```

## 真实 PostgreSQL / S3 的隔离检查

从候选源码在独立 verify 环境运行，使用项目专属 PostgreSQL、对象存储与卷。把本 PR 的 `tools/check_discovery_projects.py` 只读挂入 verify，使用集成夹具创建两套有效项目身份，分别在 m019 写入历史 Program 及版本化 S3 观测。升级 m020、通过宿主写入发现，遍历完整分页；两套身份分别尝试外部目标详情、材料与发现写入，然后核对精确记录和命令回执。带无知识依赖的发现退回 m019 并重升，重放后核对行及 S3 版本与字节。带有知识依赖的保护性拒绝由引擎集成用例独立执行。

```sh
python -m pytest -q -p tests.integration.conftest /tmp/check_discovery_projects.py
python -m pytest -q tests/integration/test_research_foundation.py::test_discovery_records_and_replay tests/unit/test_hypothesis_engine.py
```

2026-12-07 在组合候选 `08fe67e6240137e51dacb2b99bea03d43fa4f58d` 的源码上使用现有锁定依赖 verify 镜像。独立 Compose 项目 `eureka-wp02-accept-bbcb5eb7d0b3` 的两项目迁移、双向拒绝、分页与重放 1/1 PASS；引擎集成及单元负例 7/7 PASS。所属卷、网络和 IPAM 预留已清理。环境准备首轮使用了该 Compose 版本不支持的 run 参数，第二轮遇到嵌套只读挂载错误，更换为 /tmp 单文件挂载后通过。

## 首次完整 Gate 与真实浏览器

[#75 Gate 47817891747](https://github.com/Rowe1104/Eureka/actions/runs/47817891747) attempt 1，base `49f76303749f60897e40dc917861e7cab0699f06`、source `d04553ee0b0a1bc8884ce88f631fec46572d1cae`、tested `08fe67e6240137e51dacb2b99bea03d43fa4f58d`，passed=true、head_only=false。启动前 C 盘可用约 9.6 GiB、工作区盘约 247 GiB、WSL 文件系统约 806 GiB。操作者核对回环端口 19582、专用 Compose 项目 `eureka-preview-75-08fe67e62401-e0e63d23`、所属卷/网络、m020 与 ARP 1.0.0。运行时镜像摘要为 `sha256:7e1ba201e53847918819198f54e9236384c64c08411171b87ea6600ae43d2631`，Web 为 `sha256:65234acce43e6b7d56e886631dada4205b9625921f65f48abf53fc6d250958f6`。

正常宿主生成 4 个上下文、4 个问题记录、2 条假设、4 份审查及 1 个 Program。重放回执与两次 PG 导出一致。S3 精确版本 `671107e7302b8dcecc71e54699b9f92b` 的公开观测为 122 字节，SHA-256 为 `55d7b6799636dddb0a0b97da93400f152c3065c31886a46c62f5a830cf5d7bf1`。首次导出仍使用引擎旧基线的计数器预期，正确拒绝；根据新候选中每元素计 2 的公开程序修正验收输入后通过。

Chrome 158.0.8127.108 实际访问项目 `36ab6553-534f-5f42-8034-c7161d58d342`，核对了保留候选、重复拒绝、缺方法等待与未知费用等待，预测为 6，两个竞争预测分别为 2 与 4。每条审查都定位到精确假设和来源版本，登录、退出、刷新和无效身份拒绝通过。此实例无第二版假设、实验、冻结代码快照及实证结论。独立两项目演练另用第三条公开观测打破两个输入之间的相关性，实测同一稳定假设的 v1/v2 分别预测 1、3，两个精确版本分别保留独立审查的修订、保留处置。

私有工件目录为执行者工作区 `.local/wp02-acceptance/08fe67e6/`。其中 `operator.json`、`discover.json`、`persistence.json`、`projection.json`、`browser/browser.json` 分别记录操作者绑定、宿主回执、PG/S3、授权投影及 11 张截图的索引与 SHA-256。未知费用截图摘要为 `3e1cf5d22b5e2c18285c60b7279c7d740fee2c7b163e42ee6d56e39d4fa6830f`。

## 修订与独立评分回执

引擎修订后 [#75 Gate 47819676691](https://github.com/Rowe1104/Eureka/actions/runs/47819676691) 的实测候选为 `6b61b7f2cf587455866d1cc5795929ab5229a3f1`。该候选与已合 main `6114fea7aa99cedace02ee058cc5890909939297` 的树均为 `a86854bd6be032ac87db6c7ef3550e2e738e53db`。独立 PG/S3 项目 `eureka-wp02-accept-78b6adfccff1` 的双项目、分页、v1/v2 审查与往返 PASS 1/1；同目标受限首轮与公开次轮隔离、每个竞争解释的预测区分、保护性退版及其他引擎回归 PASS 9/9。该次 Preview 在激活前遇到 PR 合并，正常部署器拒绝切换并清理未激活资源。旧 slot 的状态文件及数据卷保留，web/postgres 当时均已停止；原始证据已保存。此轮浏览器与 slot 往返未运行。

独立评分方第三轮脱敏回执为 `wp02-benchmark-run-3-redacted.json`，独立读取该附件 23,229 字节并复算的 SHA-256 为 `00fa39820cc5333fd75a502ee47f7a608fa77dca20fa90382c4a6ce1847e364a`。记录对应引擎 `6d7e9987` 和评分器 #76。六类公开报告的开发场景，每臂 13 份分配、12 个独立单位、26 个候选槽、39 个预测位。完整流程提交 10，另 3 项在回执中记为 failed/invalid_output，缺回执 0。机制恢复 5/11、误发现 3/8、预测正确 22/39、覆盖 30/39；未覆盖的 9 位保留在分母中。18/18 个竞争解释各有可区分预测。三轮共 65 次执行，产品模型调用 0、费用 0。单次模型臂 13 项、正式留出、真实质量评估均为 NOT RUN。此处只核对脱敏记录，真值与封存材料保留在评分方。

使用开放的 #77 建立同 PR 的两个已验证 slot。首个同步 main 的候选 `906352a4` 同样通过隔离实库 1/1 与引擎 9/9，[Actions 47821008418 的 Python Lint](https://github.com/Rowe1104/Eureka/actions/runs/47821008418/job/146635703893) 检出新合入模块的导入分组错误，故未部署。修正导入并以 Ruff 无缓存检查全树。

执行 `rollback --pr "$PR"`，以原项目、原候选和 `export_discovery_preview.py --restored` 回读 S3/PG，对比原导出。用 `check_discovery_preview.py --rollback-run "$OLD_RUN"` 验证旧 Gate、运行镜像、端口与恢复后的授权分页；再次 rollback 返回新候选并复核其导出。原 L3、C1/C2、G0-D、真实科研及真实费用均未运行。

## #77 双 slot 实测记录

首 slot 来自 [Gate 47821583431](https://github.com/Rowe1104/Eureka/actions/runs/47821583431) attempt 1。操作者核对 base `6114fea7aa99cedace02ee058cc5890909939297`、source `77dfcd0c95957067709152c115d2943b4698537b`、tested `97914c7e0c32efca83c4fd48a6d9d058c24a4b61`、passed=true 和 head_only=false。2026-12-07 20:43（北京时间）在 127.0.0.1:19583 激活项目 `3488429b-c55d-5a32-8213-49e7d74807c4`。专用 Compose 项目为 `eureka-preview-77-97914c7e0c32-fdf28737`，m020、ARP 1.0.0，runtime 镜像摘要为 `sha256:55bd5c1e8349f97e5ae66a8c8cff13724ece4e58bedaea9cc1272be3b0cb712a`，Web 为 `sha256:d39c1a1acf78e4aa2529b44885b6b4acc46bae814fdee7559e9a816fef76b059`。启动前物理 C 盘可用 5.09 GiB，工作区盘可用 246.69 GiB。

4 个发现上下文、15 个版本及 0 份实验回执逐项与授权科研读取一致。同一命令重放后，完整持久化导出摘要仍为 `5c5b244a302d6719cc2618d18d8501f7cbcb51fefb2daf38aad9ce2ee1067e57`。S3 版本 `671106bf88086691fd2ad8dd6d11c1ca` 的 122 字节与固定小程序输入输出一致。Chrome 158 通过正常研究导航核对 14 个不同科研版本，含来源、假设及每份精确审查，保存了 11 张研究视图截图；退出、刷新、无效凭据拒绝均通过。浏览器索引摘要为 `802031c744992384e768c0df4b731870b4ab495d44ba148bd7d04c87326f8b0f`。

工件位于执行者工作区 `.local/wp02-acceptance/97914c7e/`。操作者另存私有 PostgreSQL 归档与原版本 S3 内容，归档 638,692 字节，摘要 `18b58fff3b9b6a354e9665dafcf8463616faac2236b37cca4de3b7646657b47c`，通过 `pg_restore --list` 目录校验。正常 Preview 的往返恢复使用 slot 自己的数据卷。第二候选的实际 Gate、回退与恢复所得证据随最终受测提交的 PR 回执登记。
