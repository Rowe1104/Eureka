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
