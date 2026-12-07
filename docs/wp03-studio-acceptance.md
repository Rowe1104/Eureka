# WP-03 私有 Studio 实验对账

切片 B 以 `b93f476983f375baa32c394df31e78c937e0af61` 为基线，对应[开发计划 §4、§8](03-无人值守开发计划.md)及[科研规范 §3–5](02-无人值守科研架构.md)。沿用 [WP-02 的公开合成观测](wp02-acceptance.md)。科研代码与数据版本由冻结 Manifest 和执行回执给出。平台候选、镜像和迁移由 Preview 操作者核对。

## 候选、持久化与授权读取

在 Linux/WSL 选择已包含 A 和 B 且通过适用 Quality Gate 的待合并 PR。`PR`、`RUN`、`CANDIDATE` 分别取该 PR、验证运行和实测 merge SHA。`PORT` 指定空闲回环端口，`OUT` 指向本次私有证据目录。启动前检查宿主空间及 Docker 资源。以下命令在仓库根目录运行。

```sh
umask 077
mkdir -p "$OUT"
OPERATOR="$OUT/private_preview.py"
git show "$CANDIDATE:tools/private_preview.py" > "$OPERATOR"
python3 "$OPERATOR" sync --pr "$PR" --run "$RUN" --work-package WP-03 --port "$PORT" > "$OUT/deployment.json"
python3 "$OPERATOR" mechanism --pr "$PR" > "$OUT/mechanism.json"
```

从 deployment 回执取 `PROJECT`，从活动 slot 的 `owner.json` 取专用 Compose 项目 `STACK`。容器筛选必须唯一命中该 slot。导出核对实际 PostgreSQL 版本、回执和沿源版本读取的 S3 字节。重放前后逐字比较宿主回执和导出。

```sh
CONTAINER=$(docker ps -q --filter "label=com.docker.compose.project=$STACK" --filter "label=com.docker.compose.service=private-workspace")
[[ "$CONTAINER" =~ ^[0-9a-f]{12,64}$ ]]
docker exec -i "$CONTAINER" python - "$PROJECT" "$CANDIDATE" < tools/export_mechanism_preview.py > "$OUT/persistence.json"
python3 "$OPERATOR" mechanism --pr "$PR" > "$OUT/replay.json"
cmp "$OUT/mechanism.json" "$OUT/replay.json"
docker exec -i "$CONTAINER" python - "$PROJECT" "$CANDIDATE" < tools/export_mechanism_preview.py > "$OUT/replayed-persistence.json"
cmp "$OUT/persistence.json" "$OUT/replayed-persistence.json"
python3 "$OPERATOR" code --pr "$PR" |
  python3 tools/check_foundation_preview.py --pr "$PR" --port "$PORT" --work-package WP-03 --expected "$OUT/persistence.json"
```

## 浏览器及回退

使用独立临时浏览器配置登录 Studio，从「研究」打开对应目标，选择精确实验方案，再从引用进入冻结 Manifest 和运行回执。核对实验臂、冻结版本、实际数据与独立判断。验收脚本按持久化导出校验显示字段，记录版本路径和截图摘要，并测退出、刷新及非法访问码。浏览器宿主需要 Playwright 和 Chromium。`--out` 指向新的私有证据目录。

```sh
python3 "$OPERATOR" code --pr "$PR" |
  python tools/check_mechanism_browser.py --chromium "$CHROMIUM" --port "$PORT" \
    --export "$OUT/persistence.json" --receipt "$OUT/mechanism.json" --out "$OUT/browser"
python3 "$OPERATOR" stop --pr "$PR"
```

同一 PR 有两个经验证的 WP-03 slot 时，用 `rollback --pr "$PR"` 回退。核对部署回执中的旧 run、候选、项目和镜像后，从该 slot 按 `export_mechanism_preview.py PROJECT CANDIDATE --restored` 导出，与旧导出比较，再次回退返回新 slot。存储和访问边界沿用 [Preview 运行手册](development.md#在本机预览已验证的-pr)。实测候选、回执及结果随最终 PR 登记。

## 隔离 Development 联调

2026-12-07，A `e35c58d` 与 B `567a1ff` 的本地组合树 `a42da5a7` 启动正常宿主，m021 升级、实验执行及 PG/S3 重放通过。Studio 获准的目标详情漏掉了两份已持久化回执。结果授权查询返回空元组，原布尔判断跳过了已存在的授权。证据保存在执行者工作区 `.local/wp03b/`。

采用 A `016b630df232bfb5ed3f5dad1dd91b07f92ef111` 与 B `28502438ae292b153fd0d2ec896b04b1027bfc0c`，本地组合树 `85140cc491ed8b30b594d48670516120123d8e09` 在独立 Compose 项目 `eureka-wp03b-local-5eb6f224-da9` 通过相同步骤。`/workspace` 与 PG/S3 对账匹配 1 个目标、10 个版本、4 份来源和同一 Manifest 的 2 份结果回执。主试和复验各收到 150/150 观测，各有 30 个有效独立单位，效应均为 1.0，区间均为 `[0.5040914429646035, 1.0]`。宿主回执和 PG/S3 导出重放前后逐字一致。两份回执的产品模型费用为零，判断限定于冻结的合成有限输入族。

Chrome `158.0.8127.108` 从目标经计划、假设、审查、冻结 Manifest、两份回执分别到达精确私有 Finding。逐项核对冻结分配、300 条原始观测、来源版本和效应字段，退出、刷新及非法码拒绝通过。HTTP 负例返回 401（非法访问码）和 404（当前项目中不存在的目标引用）。在独立 PG/S3 项目对同一组合运行 `python -m pytest -q tests/integration/test_counter_intervention.py tests/integration/test_research_foundation.py tests/integration/test_research_reads.py`，10/10 通过，含未获结果授权的主体及撤销授权。

私有证据目录 `.local/wp03b/a-fixed/` 保存源码组合标识、启动命令、镜像、对账和截图。PG/S3 导出摘要 `80dcbb0c0e0224cc33d71da01897cd26f68012238bbe768aa4bca1f1ae86afcc`，六图索引 `browser-local/browser.json` 摘要 `1b6c1e29560a035b4c9d20e3ff019e7b0538261de636b0862cd9863d7be728b8`。正式 GitHub Gate 绑定的 Preview 和双 slot 回退结果按后续实测单独登记。
