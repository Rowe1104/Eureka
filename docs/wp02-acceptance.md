# WP-02 私有合成发现验收

Item 116 对应[开发计划 §3、8、9](03-无人值守开发计划.md)和[科研规范 §3–5](02-无人值守科研架构.md)。原基线为 `09aec6c5`。沿用 [WP-01 的版本与权限契约](wp01-acceptance.md)及 DEV-009/012/015/016/025/027/028 的材料、科研、确认、主张、读取与恢复入口。

## 输入与判据

正常 Preview 只使用两条公开合成观测。同一配置下输入由 1 增至 2，分数由 1 增至 2，查询条件为输入 3。第一次发现须产生有可区分预测和反驳条件的候选。新命令重复研究须记录拒绝及已有研究原因。缺方法、费用未知分别须产生带重启条件的等待，实际费用分别为 0、未知。相同命令重放须返回相同精确版本，持久记录及来源内容保持一致。

每条实际假设版本均须保留问题、授权来源、竞争预测和独立审查记录。实验、科研代码快照或结论只在实际存在关联时登记。独立基准只接收评分方脱敏回执，列明运行范围、有效分母、缺失项和资源口径。真实模型和正式留出未授权。

## 私有操作者与浏览器步骤

操作者在 Linux/WSL 私有宿主检查文件系统与物理宿主空间、候选所在 PR 的完整 Gate verdict、端口、项目、卷及镜像。将成功 Gate 的三 SHA、run/attempt、镜像摘要及版本存入该次运行的私有工件目录。正常研究导航使用项目、问题、科研版本与来源。配置 `PR`、`RUN`、`PORT` 和本次输出目录 `OUT`。

```sh
umask 077
mkdir -p "$OUT"
python3 tools/private_preview.py sync --pr "$PR" --run "$RUN" --work-package WP-02 --port "$PORT" > "$OUT/deployment.json"
python3 tools/private_preview.py discover --pr "$PR" > "$OUT/discover.json"
python3 tools/private_preview.py discover --pr "$PR" > "$OUT/replay.json"
cmp "$OUT/discover.json" "$OUT/replay.json"
```

从本次部署回执和活动 slot 的 `owner.json` 取得 Compose 项目名 `STACK`。从 discover 回执取得 `PROJECT` 和 `CANDIDATE`。以下容器筛选必须唯一命中当前运行的 private-workspace。导出用 staff 的当前授权逐项核对 PG 版本和指定版本的 S3 字节。重放前后分别导出并比较完整 JSON。

```sh
CONTAINER=$(docker ps -q --filter "label=com.docker.compose.project=$STACK" --filter "label=com.docker.compose.service=private-workspace")
docker exec -i "$CONTAINER" python - "$PROJECT" "$CANDIDATE" < tools/export_discovery_preview.py > "$OUT/persistence.json"
python3 tools/private_preview.py code --pr "$PR" |
  python3 tools/check_discovery_preview.py --port "$PORT" --export "$OUT/persistence.json" --receipt "$OUT/discover.json"
```

在装有 Python Playwright 的浏览器宿主指定已安装的 Chromium 可执行文件。通过标准输入传入同一私有访问码。打开 Studio，登录后进入研究导航和目标，展开每页发现记录。按精确版本打开问题、上下文、假设、竞争解释和审查，核对每条来源的版本与摘要、实际费用、等待及重启条件。末尾退出、刷新并检验无效身份。截图和有序版本索引在 `browser.json` 所在目录。

```sh
python3 tools/private_preview.py code --pr "$PR" |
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

## 待核收

组合 Gate、正常 Preview 部署、运行镜像、浏览器截图、跨候选恢复及基准脱敏回执须逐项补录。Preview 使用同一 PR 下上一已验证 slot 执行 `rollback --pr "$PR"`，回读旧项目并对账；之后恢复本次已验证 slot，再次读取原项目及证据。原 L3、C1/C2、G0-D、真实科研及真实费用均未运行。
