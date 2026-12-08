# Eureka 运行与开发手册

适用于当前私有工程候选。后续工作包见 [03](03-无人值守开发计划.md)，每包必须提供 WP-X 私有可运行预览；此处当前命令不代表新预览功能已实现。默认 Compose 只有基础进程及公众页面；真实业务按下文私有宿主入口启动，合成研究与普通计数接入使用不同独立项目卷。禁止将演练用示例密钥或数据用于生产。真实模型/费用、外部参与及公网另批。

## 环境和本地检查

Python 3.12（具体版本见 .python-version）、uv 0.13.13、Node.js（见 .node-version）、Docker Engine 28+、Compose v2，Linux/macOS/WSL Bash。依赖与镜像由仓库锁文件固定。

```bash
uv sync --locked --managed-python --group integration
uv run --no-sync ruff format --check .
uv run --no-sync ruff check .
uv run --no-sync mypy
uv run --no-sync pytest tests/unit tests/architecture
python -m pip install -r tools/requirements-contracts.txt
python tools/check_contracts.py
cd apps/web && npm ci && npm run format:check && npm run lint && npm run typecheck && npm run build && npm test
```

隔离集成入口为 `bash tools/check_compose.sh`。全量工程验证由 Actions 执行。PR 按下方验证范围核对 Engineering quality 的计划、实测候选、回执与独立审查；纯文档记录实际文件检查及 Compose 不适用原因。

## 正常私有业务宿主

使用一个新的 Compose 项目名和独立本地卷。此入口运行内置的合成计数项目，提供一个只读/审查操作员、一个普通任务授权主体以及独立的扫描身份。完整测试栈继续使用原开发入口。以下命令在 Linux、macOS 或 WSL 的 POSIX shell 中执行，Docker Compose 须支持覆盖文件的 `!reset`。

```bash
umask 077
mkdir -p .local
cp .env.example .local/private.env
```

在 `.local/private.env` 中将 PostgreSQL、事件 Worker、Recovery、S3 管理、S3 材料代理和拒绝账本密码换成各自独立的随机值。S3 管理身份与材料代理身份须使用不同 access key。`TEST_VAULT_PASSWORD` 是基础 Compose 沿用的拒绝账本初始化配置名。Compose 项目仅用于这个私有环境。ARP 缺省端口是 `18443` 和 `18444`，Web 缺省端口是 `3000`，均绑定到 `127.0.0.1`。通过 `ARP_PORT`、`ARP_OBJECTS_PORT`、`WEB_PORT` 可调整端口。

```bash
private=(docker compose --env-file .local/private.env -f compose.yaml -f compose.private.yaml -p eureka-private)
"${private[@]}" up --detach --wait postgres objects deny-vault
"${private[@]}" run --build --rm --no-deps migrate
"${private[@]}" run --rm --no-deps material-buckets
"${private[@]}" run --rm --no-deps private-bootstrap
"${private[@]}" up --build --detach --wait
"${private[@]}" exec -T api python -m eureka.private_runtime status
```

引导在 PostgreSQL 中通过已授权内核命令建立项目、许可、初始目标和到期观察窗，并装入固定版本的合成方法、策略及有限资源。运行时以既有 Outbox Worker 和 Recovery 决策扫描消费已提交事件。Reference client 完成授权注册后，扫描按真实匹配和预算发出许可。引导可原样重试。已初始化时只核对项目、配置和账本绑定，不续期、不授予新权限，也不改写旧版本。保留配置与证书卷、主库卷、S3 卷和拒绝账本卷。Studio 通过内部 HTTPS 代理访问私有宿主，Web 容器只挂载公开证书卷。

### 登录、授权与提交

在私有终端执行下面的命令，将两个凭证文件和证书存到与其他会话分开的目录。两个凭证分别用于 Essence 登录和 `/participate` 授权。短票也须在该目录内用仅本人可读的权限保存。浏览器需信任该本地证书方可访问 HTTPS 授权页。

```bash
mkdir -m 700 .local/private-client
"${private[@]}" exec -T api python -m eureka.private_runtime ca > .local/private-client/ca.pem
"${private[@]}" exec -T api python -m eureka.private_runtime browser-code > .local/private-client/browser-code
"${private[@]}" exec -T api python -m eureka.private_runtime owner-token > .local/private-client/owner-token
export ARP_STATE="$PWD/.local/private-client"
export ARP_CA="$ARP_STATE/ca.pem"
export ARP_ORIGIN=https://127.0.0.1:18443 ARP_OBJECTS=https://127.0.0.1:18444
curl --cacert "$ARP_CA" "$ARP_ORIGIN/readyz"
```

在 `http://127.0.0.1:3000/studio` 输入 `browser-code`，验证实际项目时间线、运行和预算可见。打开 `https://127.0.0.1:18443/participate`，核对合成范围，输入 `owner-token`，批准一次并保存 `handoff.json`。从已安装项目的 Python 3.12 环境执行以下步骤。`list` 可能需要等一个决策扫描周期，领取时使用 `list` 返回的 `task_id`。

```bash
chmod 600 "$ARP_STATE/handoff.json"
python -m eureka.arp_client register
python -m eureka.arp_client list
python -m eureka.arp_client claim <task_id>
python -m eureka.arp_client context
python -m eureka.arp_client submit 1
python -m eureka.arp_client revoke
```

限时连续领取（可复用终端，Item 134）：在 `https://127.0.0.1:18443/participate` 选择 `timed` 模式、有效分钟与任务上限（`1..10`）并保存 `handoff.json`（`chmod 600`），将 `join.md` 中的计数器 JSON 模板保存为 `"$ARP_STATE/counter.json"` 后，可在同一终端自动领取、实际处理（确定性合成计数，零模型调用）、提交、空队列低开销指数退避等待并续领新到达任务，直至达限、超时、到期、中断或撤权：

```bash
chmod 600 "$ARP_STATE/handoff.json"
python -m eureka.arp_client register --max-tasks 10
python -m eureka.arp_client work \
  --template "$ARP_STATE/counter.json" \
  --poll-interval 1 --max-poll-interval 5 --idle-timeout 30 \
  --revoke-on-exit
```

也可省略显式 `register` 而在交接短票后直接运行 `python -m eureka.arp_client work --template "$ARP_STATE/counter.json" --max-tasks 10 --idle-timeout 30 --revoke-on-exit` 自动注册并进入连续领取；不带 `--revoke-on-exit` 时退出后可复用同一注册会话再次运行 `work` 或执行 `revoke` 退出。以上流程使用合成计数执行器（`counter`，`model_calls=0`）、ARP 1.0 参考客户端（`eureka-reference` / Python 3.12 POSIX CLI）及单机隔离测试参与主体，不代表独立真人 C1/C2 参与或真实模型科研。

合成任务提交状态是 `SUBMITTED`。本切片没有自动独立验证和后续多轮科研。管理、授权和客户端的代次由现有内核校验；停止或撤权后的恢复遵循已有流程。`/healthz` 表示进程存活，`/readyz` 检查迁移头、配置/持久项目、确切 S3 源版本与独立账本。授权的 Studio 运行面板和容器 `status` 命令提供研究状态；无可领任务可处于正常等待。认证、上传和材料均不走普通访问日志。

### 同卷重启和回退

先停止接入流量，再关停其余容器。合成客户端应先提交、释放或停止。在途租约的失联与到期由 Recovery 按现有规则处理。保留所有命名卷、原环境文件和项目名。

```bash
"${private[@]}" stop web api private-objects private-workspace
"${private[@]}" down --timeout 10
"${private[@]}" up --detach --wait
"${private[@]}" exec -T api python -m eureka.private_runtime status
```

重启后登录同一项目核对原任务和观察源。回退时关闭私有栈，保留这些卷，使用上一个已批准的构建和独立的开发项目名。历史账本和对象版本随原卷保留；已有业务数据的迁移不得破坏性降级。数据库或对象事故的复原走 DEV-027 配对恢复；此本地宿主的卷隔离不代表生产故障域隔离。引导身份有效期为 30 日，证书有效期为一年，长期续期与灾难恢复后的私有部署重绑定留待独立运行工作。

`bash tools/check_private_compose.sh` 在独立 Compose 项目运行空库引导、真实登录领交与同卷复验，也是现有 Compose Actions 的新增步骤。验收只使用合成内容和无外部模型的计量路径。M2 多轮及 M3-min 已有工程验收；M4 独立参与者和 C1/C2/G0-D 仍须另行核收。

### 私有 Studio 的执行器资源

在 Studio 的「运行 → 执行器资源」查看当前项目有效登记的执行器、验证与授权能力及当前准入限额。普通运营身份只读。离线模型的输入项数、UTF-8 输入字节数和响应字节数来自现有执行器实现。

如已批准在**隔离合成栈**中启用资源配置，用当前项目的 Compose 命令执行以下操作。首次引导或已有私有项目均可使用同一入口。重复引导保留原访问码，已有宿主须重启工作台服务以加载凭据。

```bash
umask 077
mkdir -p .local/private-client
"${private[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --resource-admin
"${private[@]}" restart private-workspace
"${private[@]}" exec -T private-workspace python -m eureka.private_runtime resource-admin-code > .local/private-client/resource-admin-code
```

访问码映射到该合成项目已有的管理员授权，仅在私有 Studio 使用。通过私密渠道交付访问码。保存设置时重新核对当前授权、目标登记和配置版本。停用、运行时限、各单位限额只影响后续决策与认领。新配置上限受原登记约束，正在运行的租约、Run 分配和预留按原条件结算。工作台只提供已登记资源的准入设置。

恢复时以当前配置版本重新保存上一组限额或恢复准入，并保留历史修订。迁移 `m018_executor_controls` 在空配置表时可降级。已有控制记录时保留数据卷、迁移头及施行这些限制的应用版本，必要时停止认领并向前修复。通过 `tests/integration/test_executor_resources.py` 复验项目、授权、配置持久化与实际离线模型结算。


## 正常多轮合成科研（不是实际 AGI 研究）

使用独立项目、独立随机凭据（按上文创建 .local/private.env）、独立卷。不得在已初始化普通计数项目上覆盖研究配置。

```bash
study=(docker compose --env-file .local/private.env -f compose.yaml -f compose.private.yaml --profile study -p eureka-study)
"${study[@]}" up -d --wait postgres objects deny-vault
"${study[@]}" run --build --rm --no-deps migrate
"${study[@]}" run --rm --no-deps material-buckets
"${study[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --study '{"previous":10,"current":14,"previous_score":10,"current_score":17,"previous_config":"input@1","current_config":"input@1"}'
"${study[@]}" up -d --no-deps worker recovery private-study
"${study[@]}" exec -T private-study python -m eureka.private_study status
```

自动后续由合成规则触发，不需人工逐项执行。无可用方法/资源、预算不足、到期/撤销时应保持等待或安全停止。失败知识、方法缺口/候选和 pilot 的具体复验命令见 [证据索引](04-证据与历史索引.md)；不要将 fixture 当成生产科研入口。停止后保留配置、证书、主库、对象存储和独立拒绝账本卷。不得使用 down -v 清除有效研究数据。恢复/急停按 [部署恢复规范](standards/07-发布部署.md) 和原 DEV-027 证据执行；闭锁目标未经独立批准不得复开。

## 定向复验

```bash
bash tools/check_private_compose.sh
bash tools/check_study_compose.sh
bash tools/check_method_pilot_compose.sh
bash tools/check_visibility_compose.sh
uv run --locked python -m eureka.proposal_quality --split holdout
```

以脚本现有参数及冻结协议为准。合成复算不得重复计入独立单位。仅调试单项真实集成失败时在隔离 Compose 项目运行（node 使用实际失败 pytest ID）：

```bash
stack=(docker compose --env-file .env.test.example -f compose.yaml -p "eureka-s0-debug-$$")
node='tests/integration/test_migration_heads.py'
"${stack[@]}" build migrate web verify
"${stack[@]}" up --no-build --detach --wait --wait-timeout 120
"${stack[@]}" run --rm verify python -m pytest -xvv -- "$node"
"${stack[@]}" down --timeout 10
```

原分阶段命令、旧执行器与事务诊断见 [历史开发手册](https://github.com/Rowe1104/Eureka/blob/df96741a7373188a4db389fa5cc6b0cb24c85024/docs/development.md)；现行开发任务从 [后续计划](03-无人值守开发计划.md) 进入。代码评审见 [code-review](code-review.md)。

## WP-X 预览交付要求（由 WP-00 建立，后续工作包复用）

Development、Preview、Research 使用独立 Compose 项目、环境、身份、数据库/对象/拒绝账本及预算；禁止共享可写研究卷。固定私有 Preview 地址默认 http://127.0.0.1:3000/studio，可配置端口；保留现有认证、HTTPS 与同源代理。WP-00 必须交付可复用的启动/更新/停止/回退方式、就绪检查、三环境隔离及本包浏览器验收；WP-01 和后续工作包复用该基础设施，只交付各自功能的页面和浏览器验收，不得将预览基础设施推迟到 WP-01。每次更新在操作者状态中核对实际构建 SHA、工作包和迁移/协议，在研究界面核对项目和数据类型；正常研究环境不得随开发自动更新。预览浏览器步骤、真实截图及状态/等价表对账见各包验收；无真实授权的合成预览不能冒充科研有效性。

## WP-00 CI 与研发预览规范

Engineering quality 在一个合并候选上运行 L0、适用的 L1～L3 和稳定聚合 Gate。main 的契约 push 检查继续独立运行。分组、失败证据、14 天保留期、手动 L4 和实测锁资源见 [CI 基线与映射](wp00-ci-baseline.md)。

### 在本机预览已验证的 PR

在仅供私有开发使用的 Linux/WSL 主机运行以下命令。需要 Python 3.12、可访问本机 Unix socket 的 Docker/Compose，以及对本仓库有读取权限的已登录 GitHub CLI。首次同步指定 PR 和成功的 Engineering quality run ID。部署器复核当前 PR 的源、基线和合并候选，以及对应 attempt 的 Gate、工件摘要和判定。构建源来自 GitHub 的该候选归档，启动前再次比对 PR。默认浏览器地址为 `http://127.0.0.1:3000/studio`，端口占用时显式传入 `--port`。

```bash
python3 tools/private_preview.py sync --pr "$PR" --run "$RUN" --port 3000
python3 tools/private_preview.py status --pr "$PR"
python3 tools/private_preview.py code --pr "$PR"   # 仅在负责人私有终端读取
python3 tools/private_preview.py watch --pr "$PR"  # 仅跟踪已启动的这个 PR
```

当 Docker 默认地址池不足以同时容纳两个候选时，操作者可在私有主机设置 `EUREKA_PREVIEW_IPV4_POOL`，指定已确认可用于 Preview 的 RFC 1918 IPv4 网段（/16 至 /24）。已有实例保留原网络。每个新实例选择没有主机路由冲突的 /24，先用同一 Docker 守护进程上的具名空卷原子预留该网段，再为五个既有网络分别分配 /27，隔离、出口及 Compose 项目归属沿用原配置。预留覆盖候选构建期间，清理实例时按所有者释放。运行 watch 的进程也需获得此变量。

在 Studio 输入本次访问码，打开“运行 / 运行看板”，核对实际项目、合成标识、投影水位和任务数。研究版本史沿问题、竞争假设与修订、科研 Git 或内容寻址快照、冻结实验、证据及结论追溯。平台 PR、三个 SHA、CI run、实际镜像、迁移头、ARP 版本与候选新鲜度只在操作者 status 和工程验收报告核对。退出、刷新后验证需要重新登录。自动浏览器验收从标准输入读取访问码，截图和仅含合成状态的报告写入指定目录。

```bash
python3 tools/private_preview.py code --pr "$PR" | node tools/check_studio_browser.mjs http://127.0.0.1:3000/studio "$OUT" "$CANDIDATE" "$PR"
python3 tools/private_preview.py rollback --pr "$PR"
python3 tools/private_preview.py check-isolation --pr "$PR"
python3 tools/private_preview.py stop --pr "$PR"
python3 tools/private_preview.py sync --pr "$PR" --run "$RUN"
python3 tools/private_preview.py clean --pr "$PR"  # 已关闭的 PR
```

隔离演练需要两个已通过 Gate 的合成版本。它临时启动前一个版本作为外部环境对照，实查两个 Compose 项目的数据库项目 ID、网络和卷，并验证外部版本的数据库密码、S3 身份与浏览器码均被当前实例拒绝。演练结束重新停止对照实例。真实 Research 不参与该验证。

每个候选使用新的 Compose project、私有配置、数据库和独占的对象/拒绝账本卷。引导程序生成独立项目、预算、身份与浏览器会话。部署配置与凭据位于操作者的 `~/.local/state/eureka/preview/<PR>/`，合成预置命令读取只读构建清单，并核对本实例的项目与候选。Development 沿用开发者自选项目和开发 env；Research 使用负责人另行批准的固定版本、专用身份及私有卷，预览工具的资源选择器只接受自己创建的 Preview。Studio 在预览中只读。更新先完成新隔离栈的引导，再切换 Web 并核对授权读模型；失败时恢复前一实例。回退复用原来验证过的镜像、配置与数据卷。watch 每分钟核对选定 PR 的状态、标记过期候选并仅在新候选通过 Gate 后替换，PR 关闭后清理本 PR 的卷与凭据。中止 watch 后应手动执行 sync 或 clean。停止回退后的实例或 watch 可避免自动返回较新候选。

## WP-02 离线发现

在指定候选的私有合成 Preview 执行下列命令。第二条命令读取该实例的授权观测材料，返回同一 Goal 下首次候选、重复研究拒绝、缺方法等待、未知费用等待的四个上下文版本 UUID。操作者可用 `contexts["unknown-cost"]` 定位费用待对账的记录。其 `discovery.status` 为 `waiting`，`actual_cost` 为空值，Barrier 保存原因和重启条件。Studio 通过 `research_foundation` 逐页读取，沿 `links[].version_ref` 定位问题、竞争预测和审查。重复执行返回原版本。

```sh
python3 tools/private_preview.py sync --pr "$PR" --run "$RUN" --port "$PORT" --work-package WP-02
python3 tools/private_preview.py discover --pr "$PR"
```

普通私有合成开发宿主支持 `python -m eureka.private_discovery "$PROJECT" --run-id "$UUID" < request.json`。请求给出 `goal`、绑定到该目标的观测版本 UUID 数组 `sources`、获准试验方法 `method_ref`、公开条件 `conditions`。可选 `event_ref` 指向目标创建或同目标提案事件，`knowledge_versions` 指向授权项目内的公开知识修订，`counterexample_refs` 取自同次来源。运行键、查询、输入版本及条件共同约束重放。新建 Program 绑定 Goal 创建事件，轮次材料记录在 Unit 和 Context。存在这种 Program 或非空知识依赖时，m020 拒绝降级，应恢复匹配的应用和私有数据快照。

生成侧纯函数为 `eureka.hypothesis_engine.discover(DiscoveryInput)`。观测使用 `{"schema_version":"wp02.observations.v1","outcome":"score","rows":[{"features":{"x":0},"value":2},{"features":{"x":1},"value":4}]}`。查询 `[{"id":"q1","features":{"x":2}}]` 的线性候选输出 6，零效应竞争预测 2，受容量限制的竞争预测 4。返回的 `candidate` 包含 WP-01 假设、精确来源、按查询 ID 的整数预测、依次对应竞争解释的预测和反驳值。效应比较始终以同一规则在首条观测输入上的预测为对照。每种竞争解释都须与主预测在至少一个给定查询上可区分。缺少所需特征或结果为非整数时保留缺失。研究范围为有界离线整数观测，模型调用次数和实际费用为零，未知费用单独记为空值。

## PR 的验证范围

| 事件 | Engineering quality 的实际范围 |
| --- | --- |
| Draft 新开、推送、重开 | 校验合并候选、分类，执行契约及适用的 Python/Web 快检。计划保留所有适用项，延期的实库和 Compose 留待 Ready 验收。 |
| Draft 提前验证 | 为本 PR 加 `ci-risk` 标签，执行当前变更适用的实库、Compose 及其余门禁；保留标签时后续推送继续验证，移除后恢复默认。需要完整发布候选范围时使用 `release-candidate`。 |
| 转 Ready、直接开 Ready、Ready 推送或重开 | 正常流程在 Draft 显式请求云审、处理全部问题并核实最终业务 head 审查完成及线程全解，再把同一候选转 Ready。每次 Ready 事件按 head、base、实测 merge SHA 重建计划并执行全部适用项。直接开 Ready、意外推送和重开时也执行此 CI 兜底。 |
| 增删 `release-candidate` | 按事件后的标签集合重算。保留时强制完整范围，移除后恢复当前阶段和其余标签对应的计划。 |
| 普通标签增删 | 独立并发组内跳过执行，保留当前候选的运行及必选检查。Ready 的 `ci-risk` 也按普通标签处理。 |
| 手动运行 | Actions → Engineering quality → Run workflow，选择分支与已有选项；核对该提交和第一父提交。主干 Contract validation 继续独立运行。 |

Draft 和手动验证的执行结果使用 `Preflight` 名称。合并按 Ready 运行核对 GitHub Actions 的 S0 Compose、S0 Python、S0 Web 及 Eureka Quality Gate。若 Python 或 Web 不适用，Gate 校验该候选的不适用回执后，Actions 才在对应的 S0 检查摘要注明原因所在。工作包指定完整三阶段时确保使用完整计划，并逐阶段核对日志。

普通 Markdown、契约目录的说明与索引、证据截图只检查本地链接及图片。CI 用 Docker 的 `verify-files` 目标对照 checkout 与实际复制进 verify 的文件，运行时不启动服务。设计检查器读取的 DEV、INV、SEQ、FMEA、TC 表仍执行契约校验。机读契约、冻结协议和随服务发布的 `src/eureka/join.md` 按运行输入验证。

Web 入口测试文件单独修改时运行 Web 组件检查。已列入影响表的 Studio 展示文件运行 Web 检查、真实数据库的 Web workspace L1，以及只启动 Web 容器的 `bash tools/check_compose.sh web-smoke`。该冒烟访问 `/studio` 并读取实际返回的样式表。混合变更叠加相应检查。未知路径、共享运行时、迁移、权限或 CI 编排改动保留完整三阶段和适用科研场景。发布候选标签、常规手动运行与本地 `bash tools/check_compose.sh` 保留完整入口。

## WP-04 有限本地研究对象

### Item 132 双轮开发域探索

在独立 Development 项目引导已批准的目标，记录项目、目标、程序物理版本和实际运行镜像。宿主的
`bounded-study@3` 记录通过既有 Operations/Research 双权限研究读面展示。每轮先提交冻结预测，
独立事务再预留干预，随后读取本地程序。进程在预留干预后丢失时保持未决。第二轮从第一轮已提交的
测量读取准确条件、读数、冻结/测量版本与源对象标识，候选需引用该读数并说明新实验理由。

Owner 在私有 Item 132 的放行须绑定[样例](../tools/examples/item132-c2-approval.example.json)
所列字段，其中有效决定值为 `owner_c2_released`。协调方将签发的原始 UTF-8 文件
`c2-approval.json` 放到双方约定的本机研究目录，并在 Item 独立登记文件 SHA-256。
每槽预留时，宿主用锁定的 Codex 二进制和同一登录环境读取原生账号及普通订阅额度，
将快照写入该槽账本，并把其摘要绑定到 PG 预留。投递前后分别保留原生快照。使用
ChatGPT 登录、内置 OpenAI provider 和标准速度；信用余额或付费状态异常、普通额度
不可用、窗口重置或计量缺失时等待。零增费按同一未耗尽窗口的前后回执及实际标准渠道判读，
自动充值开关和供应商账单均未从该协议观测。[订阅额度和 credits](https://help.openai.com/en/articles/12642688)

将包含批准文件的本机研究目录只读挂载到专用 Development 工作区容器的
`/run/eureka-sort-release`，设置 `EUREKA_SORT_DOMAIN=development`、
`EUREKA_SORT_OWNER_PIN` 和 `EUREKA_SORT_CANDIDATE`。每个值取自已核验的实际部署与批准。
协调方收到撤回后，在本机研究目录创建 `withdrawn`，Windows 控制器和运行容器读取同一标记。
权威内核也支持撤销授权。批准或费用未知时保留原槽位和等待记录。

在零产品出站下执行 `python tools/probe_codex_request_bound.py --item132` 验证本机客户端配置。
实际放行后，在该研究的中性空目录 `D:\EurekaRun\3bd1c8f0-6cf8-4517-b459-5f7b081ca41f\workspace`
打开隔离 Orca 终端，使用获准候选内脚本的绝对路径。脚本自行推进两轮。
签发前可在同一终端运行只读的订阅检查，命令只返回账号和可用额度。

```powershell
python $bridge --subscription-check --account $accountRef
python $bridge --container $immutableContainerId --project $projectId --account $accountRef --approval-sha256 $ownerItemPin
```

原始应用消息、回答、原生 CLI 事件、额度快照和投递记录位于约定目录的两个 `slot-N/journal.sqlite3`。
根目录的独立账本绑定项目、容器、批准与共同窗口。故障后在同一终端环境用相同参数再次运行，
已占用的提交只按原始请求和线程核对。保留专用卷及受限原始证据，停止本次服务。已有研究版本
使用现有 append-only 表和项目写锁，升级无需新迁移。

在新的独立私有部署完成迁移、对象桶准备后，使用上方私有 Compose 命令数组初始化获准目标。设置 `GOAL` 为操作者获准的上层目标文本，`PROJECT` 取引导回执。保留原部署以及数据库和源对象卷。

```bash
"${private[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap --bounded-goal "$GOAL"
"${private[@]}" --profile study up -d worker private-study
"${private[@]}" exec -T private-study python -m eureka.private_study status
"${private[@]}" exec -T private-workspace python -m eureka.private_bounded "$PROJECT"
```

Research Worker 投递 Goal.Created 后，宿主在已批准的开发输入上实际执行固定插入排序，记录比较次数。最后一条命令通过同一宿主重读或续办。每条记录在 `research_foundation(goal).records[].payload.bounded_study` 有精确版本、上一版本、轮次及处置。完整计量视图要求有不受预算范围限制的 operations_read，并具有来源读取权限。正常产品入口当前落在 `product_coverage_unavailable`，未发送回执记录本请求 0 次使用，产品全局累计用量未知。

工程验证通过进程内替身提交结构化问题、区分预测和有限试验输入。排序程序实际执行；宿主按观测计算独立判别，把负结果或未区分结果带入后续输入。工程用量在同一数据库跨项目和进程累计，首笔预留后 30 分钟到期，上限 8 次。未知发送占用原槽位，新进程只按原请求查回执。运行 `python -m pytest -q tests/integration/test_bounded_host.py tests/unit/test_bounded_study.py` 需独立 PostgreSQL 和版本化 S3。停止使用 `"${private[@]}" stop private-study`，同一部署重新启动可接续。已有研究记录或用量流水时，m022 拒绝降级，应保留数据并向前修复。

在 Windows 执行 `python tools/probe_codex_request_bound.py` 可用本机 Codex 和空身份在回环替身上复测。0.174.0 在关闭传输重试、Shell、插件和多 Agent 等能力后，正常完成、流断开、未知工具调用三种响应分别观测到 1、1、2 个推理 POST。C1-129 的等待记录保留原始含义。[Codex 配置](https://developers.openai.com/codex/config-reference/) [订阅内用量与 credits](https://help.openai.com/en/articles/12642688)

### e1548 开发排列与匿名读数

使用上方正常私有宿主的独立环境文件，另外指定一个全新的 Compose 项目名及空卷。引导时显式登记练习授权。已有研究项目保持其原有引导模式。

```bash
private=(docker compose --env-file .local/private.env -f compose.yaml -f compose.private.yaml -p "$PRACTICE_PROJECT")
"${private[@]}" up -d --wait postgres objects deny-vault
"${private[@]}" run --build --rm --no-deps migrate
"${private[@]}" run --rm --no-deps material-buckets
"${private[@]}" run --rm --no-deps private-bootstrap python -m eureka.private_bootstrap \
  --bounded-goal 'Development exercise for local comparison counts' --bounded-practice
"${private[@]}" --profile study up -d --wait worker private-study private-workspace
```

将引导回执的 `private_project` 值赋给 `PROJECT`。原宿主收到并处理 Goal.Created 后，运行以下命令。分配输入要求明确的开发用途、一个随机 UUIDv4 槽位、2–16 个互不重复且连续的零基相对秩，以及两个不同的整数预测。每个项目最多登记 10 个条件，每个槽最多提交一个读数。

```bash
run=("${private[@]}" exec -T private-workspace python -m eureka.private_bounded "$PROJECT")
"${run[@]}"
SLOT=$(python3 -c 'import uuid; print(uuid.uuid4())')
SPEC=$(printf '{"purpose":"development_practice","slot":"%s","ranks":[2,0,3,1],"predictions":{"primary":5,"rival":6}}' "$SLOT")
ALLOC=$(
  printf '%s\n' "$SPEC" | "${run[@]}" --practice allocate |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["allocation_version"])'
)
"${run[@]}" --practice measure --slot "$SLOT" --allocation-version "$ALLOC"
"${run[@]}" --practice blind --slot "$SLOT"
umask 077
"${run[@]}" --practice exposure > .local/wp04-practice-exposure.json
```

示例读数为 5 次键比较，判为 `primary_only`。分配和读数各有独立版本，后者引用冻结的分配。回执丢失时沿用同一个槽位、原始分配载荷和分配版本，可跨进程重读同一已提交结果。预测或排列变化须使用新的未接触条件。匿名读数使用现有 staff 读权限，仅返回槽位、预测、比较次数、判定和开发标记。接触导出需要项目管理权限，包含精确源对象版本、已分配相对秩、分配和实测版本。容器运维权限能读取管理配置，角色隔离只演练输出边界。

保留接触导出和环境卷。正式样本准备如另行获批，应排除所有已接触开发输入，包括仅分配未测量的排列、本节示例和条目测试中的排列。练习项目的 Orca 研究渠道关闭。可用 `"${private[@]}" --profile study stop private-study private-workspace` 暂停入口，使用同一项目和当前兼容镜像重启读取。需要回退旧版本时，先停入口并保存开发接触记录及当前卷快照，使用原镜像和练习前的匹配快照另起部署。

### e1529 一次性开发试验

e1529 授权只提交一轮，从首次打开单轮流程起 30 分钟，沿用现有 ChatGPT 订阅和 Orca。实际推理请求数可记未知。该授权使用专属机上日志和 `bounded-study@2` 版本。部署容器须显式设置 `EUREKA_C1_DOMAIN=development`，Preview 不参与。m023 在一套数据库内只允许 e1529 一条预留记录。有历史记录时保留卷并向前修复。

操作者在本机确认原生计费页和活动 Orca 账号一致、余额为零、自动充值已关闭，将观察时间、账号、`authority`、`source=account_matched_native_billing_ui`、`auto_reload=false`、`credit_balance=0` 保存为 `%LOCALAPPDATA%\Eureka\research\C1-130-e1529\coverage.json`。记录文件的 SHA-256。原生桥在新会话发送前重新通过产品协议核对普通订阅、可用额度以及 credits。运行以下命令需本机 Orca、正常登录的 Codex CLI、Windows 64 位 Python 和批准的 Ubuntu-24.04 Docker 部署。

```powershell
python tools/run_orca_c1.py --container $containerId --project $projectId --account $accountRef --coverage-sha256 $coverageSha
```

宿主只导出已批准的目标、实际数字观测及固定响应结构。在空 Orca 文件夹中新建科研终端，Codex 创建新线程，标准输入只写一次。工具、记忆、技能发现、API key 环境、用户配置与仓库指令均隔离。Windows Job 绑定子进程寿命，宿主持续核查当前授权及截止时间。机上 SQLite 预留与发送意图跨进程和部署保留，恢复沿原编号登记回执。保持该目录及科研卷以备审计，不得删除账本以重新发送。整轮用量及回复来自新科研线程，后台请求数缺失时显示未知。结构无效、计费未知或到期会留下等待记录。

若已有成功退出的执行回执但线程投影滞后，可运行 `python tools/run_orca_c1.py --reconcile`。该入口只查询原线程和订阅用量，以原研究目录、线程 ID、单轮 ID、模型及回复摘要为界登记新版本。产品分页尚未返回数据时，只检查该线程元数据指出的精确科研记录。核账时间晚于截止仍可登记原轮用量，已过期的研究不会据此启动新干预。
## 阶段 A 私有离线发现入口

在已初始化的私有开发环境中，用同一项目、同一操作者和同一 run UUID 运行两次下列入口。首次标准输入包含 `request.goal` 和 `request.sources`，分别为已登记的高层使命及其获准公开观测的精确版本 ID。宿主读取项目的批准方法和资源上限，返回冻结的 `context_version_ref` 与 `prompt`。只有批准映射包含 `counter_panel` 时，prompt 才包含该有限方法的公开用法。

```sh
python -m eureka.private_discovery "$PROJECT" --agenda --run-id "$RUN_ID" < command.json
```

第二次输入携带同一个 `request` 和 `replay`。合成工程案例用 `{"format":"synthetic_json","content":"…"}`，content 是符合冻结 prompt 中 schema 的 JSON 文本。Codex 原生单轮、无工具的 exec JSONL 可直接作为 `codex_exec_jsonl` 输入。受权的专用 Codex 工作区也可通过下列只读适配器，从绑定的单轮会话取得 `codex_thread_read` 回放对象。该命令用本机 Codex app-server 检查工作区、thread、turn、实际用户输入和最终答复。在没有单独授权的研究线程时，用合成材料验证协议。

```sh
python tools/read_agenda_turn.py "$DEDICATED_WORKSPACE" "$THREAD_ID" "$TURN_ID" < frozen-prompt.json
```

`AgendaHost.selected(ctx, goal, selection_version)` 返回 B 所用的选题、冻结上下文、研究单元、假设、审查及确切来源版本。再次提交须使用原请求及同一内容摘要。缺少完整答复时保留等待记录，可在原键继续。结构无效的完整提交会留下拒绝记录。选择记录保存所有候选、政策版本、分数和未选原因。授权、计划冻结和执行许可仍在相应命令中裁决。

这些入口的模式为 `offline_replay`，研究调用和本次增量费用均为 0，原始供应商结算回执缺失。将来真实派发须先绑定候选、获准 Codex 账号与客户端、材料、执行与网络边界、调用/token/费用/时限和原键计量；既有 WP-04 专项授权只适用于其原范围。

### 原生 Codex 派发的零研究调用验收

在独立 Development 部署中，`tools/run_agenda_turn.py` 使用 `--agenda-native` 的 DARE 入口预留一次原键提交，在事务外启动实际 Codex CLI。它使用空凭证目录、只读沙箱、禁用工具和回环推理地址。合成接收器在响应前复核同一许可、精确 prompt 和请求上限。宿主按原键核对 thread、turn、模型、响应和计量，然后原子写入选择和工程结算。模式为 `codex_native_loopback`，token 由合成服务端提供。

宿主从可信部署环境取得 `EUREKA_AGENDA_DOMAIN=development`、候选 `EUREKA_AGENDA_CANDIDATE`、独立审批摘要 `EUREKA_AGENDA_OWNER_PIN` 和只读挂载的 `/run/eureka-agenda-release/approval.json`。批准字段见 `eureka.dare.agenda_admission.AgendaRelease`。其中绑定精确冻结输入、候选与镜像、客户端摘要、账号、目的地、期限及资源上限。本地替身账号为 `no_credentials`。同目录出现 `withdrawn` 即阻断后续活动。没有批准时禁止派发。Windows 工程验收入口如下。

```sh
python tools/run_agenda_turn.py CONTAINER_ID PROJECT_UUID RUN_UUID request.json fixture-answer.json ORIGINAL_JOURNAL_DIR
```

`request.json` 是 goal/sources 对象，`fixture-answer.json` 是绑定原请求的合成答案。每个 run 使用专属日志目录。中断后用原参数重入，只恢复原键已有的交付记录；无法确定发送结果时保持 UNKNOWN。

Codex CLI 0.174.0 在禁用工具和显式重试后，一次 exec 仍可能产生多个推理 POST。其 turn/start 接口缺少能在派发前强制实施的总 token 和推理请求上限。原有按后台请求数和 token 硬封顶的 agenda 放行记录仍返回 `codex_hard_meter_unavailable`。e1714 的普通订阅排序研究使用下方独立的时间窗口批准及正常入口。旧 WP-04 发布文件只适用于原研究。

新建 Development 项目时，在 `python -m eureka.private_bootstrap --study "$OBSERVATIONS" --agenda-counter-goal "$MISSION"` 后可加 `--agenda-rounds 1`、`2` 或 `3`，默认一轮。研究包仍按每轮 300 action、9750 world_tick 配置。初始项目账户分别为 300 / 18601、600 / 28351、900 / 38101（action / world_tick）。后两档每多一轮增加该轮的实际用量，末轮沿用原单轮的峰值预留余量。每轮可产生一个主实验和一次独立复验。轮数进入初建清单摘要，重复初始化时核对该摘要；改轮数须另建项目。

已完成的本地原生回执可在期限后按原请求、冻结提示、授权摘要、thread/turn 和计量身份对账。当前 grant 和材料读权仍须有效。宿主登记 `reconciled_after_deadline`、真实的回环计量及答复摘要，保留历史记录；过期交付不产生新选题或发送权。


### 公开排序研究的普通订阅运行

新建 Development 排序项目时使用 `python -m eureka.private_bootstrap --bounded-goal "$MISSION"`，启动该项目的正常事件消费者。时间窗口批准记录使用 `subscription-window@1`，绑定唯一 study UUID、project、goal、manager grant、公开使命摘要、实际候选及 runtime image、Codex 0.174.0 二进制摘要、普通订阅账号和 Orca 账号、gpt-6.2-sol/medium。只准公开整数排序条件和本次经复核的测量。批准时冻结 issued_at 和 not_after，并从独立受信配置固定 SHA-256。启动排队时间计入窗口。宿主以只读方式装载 `/run/eureka-sort-release/subscription.json`，使用 Development 域及 `EUREKA_SORT_OWNER_PIN`、`EUREKA_SORT_CANDIDATE`。原 WP-04 两轮批准与本次批准分别验证。

Windows 控制器使用空 `D:/EurekaRun/<study>/workspace`；把同一批准文件放在 `%LOCALAPPDATA%/Eureka/research/subscription-<study>/subscription.json`。从空目录执行：

```sh
python /path/to/repo/tools/run_sort_study.py --subscription STUDY_UUID --account PROVIDER_ACCOUNT --project PROJECT_UUID --container FULL_CONTAINER_ID --approval-sha256 APPROVED_PIN
```

进程自动根据 DARE 已提交状态准备/预留、发出单轮原生请求、核对原 thread/turn/模型/档位/提示摘要、保存实际用量、冻结预测、运行白名单测量并独立复算。下一轮据公开测量选择新实验、停止或等待。相同入口恢复原窗口和原 journal；已发出的未知请求占用原键，禁止重发。普通订阅须禁用额外积分和 API 计费；没有合格账号、无法确认费用、签名绑定失效、撤权或到期则停止。后台推理 POST 数不可核实，记录为未知。
