# WP-01 科研基础包级验收

开发基线为 `71e04f01073d11ca498ad7f02cbee43c37fb87ed`。该提交的[契约检查](https://github.com/Rowe1104/Eureka/actions/runs/47791257028)成功。候选、宿主实测及首败分别如下。验收范围以[工作包计划 §2、8、9](03-无人值守开发计划.md)和[科研规范 §3、5](02-无人值守科研架构.md)为准。

[Studio #71](https://github.com/Rowe1104/Eureka/pull/71) 已合入 main。源提交为 `40b94e1d997d6f66b691cee23d39bd21565cbb9b`，受测候选 `f93c6030b196ed3f302921688871a2db39705546` 与 squash 提交 `c5cf4077f70ab33cacbabd15057e9becae50d2b2` 共享 Git 树 `c6d38a948f7f6b9e010740bd89477ecef5689df8`。

[后端 #73](https://github.com/Rowe1104/Eureka/pull/73) 随 `4a1421dabdd884c450211768d075d99cf3e36b84` 合入。#72 从此主干构建的第一个包级候选为 `46583eef6c09574d4f7908d02cf099971c0342a9`，源提交 `cfaec511243a57ed13f381eb2ccd1e5afd499481`。

首候选的 [Engineering quality，attempt 1](https://github.com/Rowe1104/Eureka/actions/runs/47802054478) 已通过。另以此候选归档在独立 PG 16.16 与 S3 执行以下检查。

| 检查 | 首候选结果 |
|---|---|
| `bash tools/check_foundation_migration.sh` | PASS。m018 旧 Goal 和对象、空历史降级、带数据降级拒绝、恢复与重放、真实过期授权读写拒绝、撤回重放和引用拒绝均通过。源工件 SHA-256 为 `eb5bd2d3ffb079e48b6ad1b73ab8f5acc9787995a0eaad820bd998bcd4c7134c`。 |
| 双项目边界探针 | PASS，1/1。两份合法项目身份在同库内各自读取自己的 Goal，双向外部详情、来源和固定版本引用均拒绝。 |
| `python tools/run_integration.py --workers 3 tests/integration/test_research_foundation.py tests/integration/test_confirmation.py tests/integration/test_protocol_replacement.py tests/integration/test_claims.py::test_tc22_competing_compatible_synthesis_concurrency_and_reopen` | PASS，20/20，零跳过。覆盖实物冻结、缺证据升级、历史保护、EVP 确认、复算和替换。 |
| 正常 Preview | FAIL，runtime 镜像构建时 containerd 创建临时挂载目录返回 I/O 错误；清理该实例的地址预留时文件系统为只读。宿主 C 盘剩余约 68 MiB，实例未激活。该轮预置、浏览器、运行镜像摘要及实例回退为 NOT RUN。 |

## 验收数据和比对方法

使用一次性合成计数器项目。保留宿主原 Goal 作为历史对照，在同一项目新建一个 Program 对应的 Goal。第一个问题研究相同输入重复出现时输出是否变化，第二个问题研究输入次序改变时输出是否变化。第一个问题登记按条累加与按值去重两种竞争预测，修订时保留原假设版本及指向该版本的审查。成果引用实际产生的私有合成工件，记录适用条件、贡献及独立价值。缺少的运行条件记为 unknown。

预置从私有命令回执取得稳定 ID 和版本。对账输入由同次隔离库的只读查询及指定版本的对象读取产生。每个 Goal 的 `item` 为列表项，`records` 和 `receipts` 为该身份可见的持久记录；时间按读取契约序列化。根对象含 `project_id`、`tested_candidate_sha` 和 `goals`。导出独立于 HTTP 返回。对账工具从 `entry` 校验候选、项目和合成标记，遍历列表及每个 Goal 的全部详情页，按版本和回执 ID 检查集合、字段、重复项。该检查与浏览器点击、截图分别记账。

## 私有宿主实测

`c1207deb305e52bce44b50ed22eb1110d9460d10` 是 [#72 Gate 第 47804961244 次运行](https://github.com/Rowe1104/Eureka/actions/runs/47804961244) attempt 1 的合并候选。源为 `db92f7f46798c6a55dc5b88f39b57765050b5878`，基线为 `4a1421dabdd884c450211768d075d99cf3e36b84`。12 月 7 日 19:20（北京时间）启动 sync 并在 127.0.0.1:19482 激活。独立项目 `eureka-preview-72-c1207deb305e-1a36b120` 与实际浏览器项目 `d22d9f96-2d94-5f97-8c65-19f8928986b3` 绑定。Studio 与容器实查的 runtime 为 `sha256:27646e69d7fa9a00328debc0021632387fbd77e33a5b86c8baf6646f544d9c2b`，Web 为 `sha256:42c90988187f7715e140b637a36d542c3626f9ea392779fd5659cf1ee4f9e56d`。迁移为 m019_research_foundation，ARP 为 1.0.0，EVP 插件 schema_version 为 1.0，数据标记 synthetic。

经正常启动、授权命令和 S3 版本回读取得 122 字节观察源及 101 字节代码包，SHA-256 分别为 `eb5bd2d3ffb079e48b6ad1b73ab8f5acc9787995a0eaad820bd998bcd4c7134c` 与 `9c871f18ba650ad26898d5145b04e2cd8ee3ef999cdedfacaab236c0f67621cb`。冻结代码对单值、重复值分别返回 1、2；PG 与授权 Web 对账为 2 个 Goal、12 个版本、1 份回执。Chrome 158.0.8127.108 有头部构建事实、问题列表、v1 审查、v2 修订、Manifest 回执、证据要求及衍生成果的真实导航证据，导航结束的新 entry 与初始事实一致。退出、重载与无效身份拒绝通过。

截图和原始导出保存在执行者私有工作区 `.local/wp01-acceptance/<tested_candidate_sha>/`。本候选 `browser-full-recheck/browser.json` 列出有序的实际版本和截图摘要。完整 Manifest 截图 SHA-256 为 `6c9dfea5c90673f72c36c0c8bb210038aff8820aa4f78fe3e6baac1c2a98fa35`。补录长页时有一次无效登录断言超时；等待真正的新文档加载后重复同路径通过。正常宿主重启后复用了原项目和镜像。

隔离负例探针双向通过 1/1；同候选独立 PG/S3 科研基础、冻结、确认、复算和协议替换通过 20/20。迁移演练回读旧工件字节、拒绝有数据退版和到期写入、验证撤回重放。Actions 的四个 write 分片依次为 12、94、93、53，empty 与 persisted 各实跑 12，其余 240 项按阶段无关复用。

## 包级验收矩阵（c1207deb）

| 场景 | 操作与成功判据 | 本包实测 |
|---|---|---|
| 候选与资源 | 记录同次 Gate 的 source/base/tested SHA、run/attempt、runtime/Web 镜像摘要、迁移头、ARP/EVP 版本、端口、Compose 项目及所属卷/网络；确认只有回环 Web 端口。 | PASS，Gate 三 SHA 与在用镜像一致 |
| 根目标与历史 | 通过授权命令创建一根两问题、竞争假设及其余逻辑类型。核对九种 kind、稳定 ID、从 1 开始的 revision；历史 Goal 的 Program 引用为空，无新增 Manifest。 | PASS，2 个 Goal、9 种 kind、2 个问题 |
| 修订与关系 | 初次审查引用假设 v1，追加 v2，再读 v1、摘要、来源和关系。旧审查仍定位 v1，两个问题和两种预测在 Web 可辨认。 | PASS，v1/v2 和审查固定引用对账 |
| 实物与冻结 | 从版本化 S3 读取实际代码字节并复算 SHA-256，对齐 PG 和冻结 Manifest 中的版本及摘要；追加运行回执后原冻结内容和版本不变。 | PASS，12 条版本、1 条回执、2 个 S3 实物 |
| 成果与证据 | 核对负面或衍生 Finding、贡献来源、限制、科学判断及价值字段。证据不足的正式升级应拒绝，原判断、预算及独立单位数保留。 | PASS，私有衍生 Finding 与证据不足负例 |
| 当前权限 | 用两个隔离合成项目和一份已过期的合成授权验证读写边界；拒绝后核对记录、关系、回执和可见范围。 | PASS，同库双向拒绝及临时 grant 到期拒绝 |
| 工件完整性 | 提交与实物不符的对象版本或摘要，检查命令拒绝且无冻结版本或回执产生。 | PASS，错误代码摘要被拒绝，导出版本集合精确匹配 |
| 重放与撤回 | 在相同命令 ID 下重放成功写入/冻结/回执，核对返回身份与行数。撤回一个合成版本后，对齐历史回读、当前可用范围及再次引用的结果。 | PASS，预置命令重放、迁移演练撤回及后续引用拒绝 |
| 独立性 | 记录同一数据和评分条件下首次计量与复算后的独立单位集合，差集为空；保留两次操作的实际来源。 | PASS，TC-22 同样本换评分器复算新增 0 个独立单位 |
| 数据库迁移 | 在一次性副本中从 m018 带旧数据升级，写入新版本、冻结和回执。走受支持的降级或保护性拒绝路径，重升后核对旧行、新版本、摘要、回执和对象。 | PASS，m018 带旧行升级、空历史退版、新历史保护和重升 |
| Studio | 正常私有登录，逐项打开目标、两个问题、竞争假设及修订、计划、Manifest、证据要求和成果；与 PG/S3 导出逐页对账。截图记录导航和版本标识，退出并刷新复验。 | PASS，真实 Chrome 导航、退出、重载与无效凭据拒绝 |
| 工程回归 | 记录同候选适用 Actions、契约、ARP、EVP、Compose 三阶段或各自实际复用依据。对未命中的回归另列实际命令和结果。 | PASS，write 252/252；empty、persisted 各实际 12/12 |
| 回退与恢复 | 使用指定 Preview PR 的独立状态和卷恢复上个已验证实例，复核项目、原镜像、历史版本及在用端口；恢复本次候选后再次对账。 | 当前仅有一个成功 slot，跨候选回退待下一次 Gate 成功 |

对应既有 DEV-009/012/015/016/025/027/028 的材料、科研、确认、主张、Web、恢复与集成路径，重点为 INV-019/022/023/024/031，SEQ-07/15，F-09/10/16/17/18 与 TC-09/13/18/22/28/34。详见[不变量](standards/18-系统架构不变量规范.md)、[时序](standards/19-核心业务交互时序设计.md)、[风险](standards/20-系统风险分析与FMEA.md)和[MVP 验收](standards/21-MVP系统验收方案.md)。

## 运行与回退

在 [WP-00 私有运行手册](development.md#在本机预览已验证的-pr)指定的 Linux/WSL 宿主执行。`PR`、`RUN` 指向同时含后端与前端的开放 PR 及成功的 Engineering quality 运行。`PORT` 是本次分配的空闲非特权端口。`EXPECTED` 是本次受限持久化导出，浏览器码由管道传递。

```sh
umask 077
python3 tools/private_preview.py sync --pr "$PR" --run "$RUN" --port "$PORT" --work-package WP-01
python3 tools/private_preview.py status --pr "$PR"
python3 tools/private_preview.py seed-foundation --pr "$PR" > "$EXPECTED"
python3 tools/private_preview.py code --pr "$PR" |
  python3 tools/check_foundation_preview.py --pr "$PR" --port "$PORT" --expected "$EXPECTED"
python3 tools/private_preview.py code --pr "$PR" |
  node tools/check_studio_browser.mjs "http://127.0.0.1:$PORT/studio" "$OUT" "$CANDIDATE" "$PR" --foundation "$EXPECTED"
```

前一已验证 slot 存在时执行 `python3 tools/private_preview.py rollback --pr "$PR"` 并用 `status` 核对。首版只有一个 slot 时可执行 `stop --pr "$PR"` 停机，然后以原候选 `sync` 恢复。迁移退版在隔离副本演练。单包截图、PG 摘要和 S3 digest 仅取自当前合成实例。

从候选源码运行 `bash tools/check_foundation_migration.sh` 会创建独立的合成 PG、S3 和拒绝账本，使用随机账号与密码。容器通过内部网络访问服务。该命令从空库安装 m018 和正常合成研究项目，随后执行升级、两种降级路径、过期授权和撤回检查，退出时清理资源。默认地址池不足的宿主可沿用 WP-00 的 `EUREKA_PREVIEW_IPV4_POOL` 设置。

项目边界可在同候选的独立 verify 环境复验。启动 postgres、objects、deny-vault、restore-objects，升级数据库至 head。以只读卷将 `tools/check_foundation_projects.py` 挂载至 verify 容器同名的 `/app/tools/` 路径，执行 `python -m pytest -q -p tests.integration.conftest tools/check_foundation_projects.py`。两套测试身份和材料由集成夹具建立，Goal 与版本使用正式命令创建；同一个数据库中两边均须只读到自己的列表和版本，拒绝外部详情、来源和固定版本引用，最后核对仅有两个版本与两份写入回执。

## 已有证据与未测范围

- 准备阶段在 WSL 的独立 Compose 项目 `eureka-wp01-accept-uuyxxixt` 使用后端 `4e1ab89513bf35cea63212a72640a8c5d5e8ff8c` 与验收脚本工作副本执行 `alembic upgrade head` 和 `python tools/run_integration.py --workers 1 tests/integration/test_research_foundation.py`。真实 PG/S3 上研究链、冻结/回执、撤回与保护性退版同一集成用例 1/1 PASS，整组退出码 0。此项使用后端测试夹具。首次准备因 Docker 默认地址池已满无法启动，改用已有 IPAM 预留独立网段后通过，已清理所属容器、卷、网络和地址预留。
- 准备阶段以 `37b80e478c4613ce81cbbbd98997d63f5e7a9f6f` 和本次验收脚本执行独立迁移演练。项目 `eureka-wp01-migration-6dd9d23643ce` 通过 m018 正常启动、空历史降级、带新版本的降级拒绝、重升与命令重放。前后同一合成源的 SHA-256 为 `eb5bd2d3ffb079e48b6ad1b73ab8f5acc9787995a0eaad820bd998bcd4c7134c`，Goal 整行、对象版本及字节一致。临时 grant 到期前可读写，到期后两项均拒绝；撤回重放返回原回执，再引用被拒绝，最后实查两条版本与一条撤回。退出码 0，所属容器、卷、网络和地址预留已回收。
- [WP-00 验收](wp00-acceptance.md)记录了真实 Preview 启停、镜像、宿主隔离、浏览器和回退。
- [PR #57](https://github.com/Rowe1104/Eureka/pull/57) 的合并候选 `f146a481399733d67480ab09ab49496309c0eca8` 通过 Compose 248/248、11/11、11/11 及私有合成路径。该候选的 S3 并发和恢复证据按[当前能力清单](01-当前能力.md)追溯。
- 原 L3 两名独立参与者、原会话客户端隔离和退出、真实自有模型、公开与生产均为 NOT RUN；C1/C2/G0-D 待独立授权。合成计数器产生的记录限于工程验收。
