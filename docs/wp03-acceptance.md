# WP-03 私有离线整包验收

切片 C 依据[开发计划 §4、§8](03-无人值守开发计划.md)及[科研规范 §3–5、§7](02-无人值守科研架构.md)，复用 DEV-009/012/013/015/016/025/027/028 的材料、编译、许可、确认、主张、读取和恢复入口。本轮为可干预合成程序的独立工程复验。输入从 [WP-02 公开合成观测](wp02-acceptance.md)开始。真实科研、独立真人、正式留出及 C1/C2/G0-D 均未运行。模型调用和新增科研费用均为 0。

## 版本和独立运行

派发基线为 `b93f476983f375baa32c394df31e78c937e0af61`，主干 Contract validation [47834864662](https://github.com/Rowe1104/Eureka/actions/runs/47834864662) 成功。最初指定的 A `016b630df232bfb5ed3f5dad1dd91b07f92ef111`、B `28502438ae292b153fd0d2ec896b04b1027bfc0c` 和当时远端 B `567a1ff80a273cf0cc60f19e73393f7af376748f` 对象均存在。最初两个指定提交的公共祖先为派发基线，`git merge-tree --write-tree` 复算为 `85140cc491ed8b30b594d48670516120123d8e09`。B 的旧运行仅作入口参考。

实际本地复验使用 [#82](https://github.com/Rowe1104/Eureka/pull/82) A `6e66055176c88106032d45d1e15fae28f8f32486` 与 [#81](https://github.com/Rowe1104/Eureka/pull/81) B `003c4dc167605306588a43cb361d24f600bd6cb1` 的组合树 `87d25da66774577add00c12cd86d08bd8bc3d9c8`。本地组合提交 `1a885050378be806705eb089b807c76b9528edd8` 的两个父提交即上述 A 和 B。2026-12-07 在回环端口 `19613` 使用正常 Preview 容器和独立引导项目 `53472115-654e-556a-8e3f-14c6a34d2e3f`、Compose 项目 `eureka-wp03c-339b1845-af8`、全新数据库和对象存储卷及浏览器访问码。迁移 `m021_counter_runs`，ARP 1.0.0。运行时镜像 ID 为 `sha256:922f5e22ccfec06a8e2e94d9a554460f92861cf5fb83c9f8f0aa563dc2d69906`，Studio 镜像 ID 为 `sha256:0f605649049a60276945d71f934f76ea45a439891e10db621a2ff4e62d0e819c`。正式 Preview 候选及回退证据待两项前置合入后登记。

## 复跑

从同时包含切片 A、B 且完整 Gate 成功的选定 PR 取 tested SHA，使用切片 B 对账手册中的 `sync`、`mechanism`、PG/S3 导出和浏览器命令。保持 Preview、Development 和 Research 的项目、凭据及可写卷隔离。记录 run/attempt、源 SHA、基线 SHA、实测 SHA、镜像和实际协议迁移。独立核对时用全新 slot、本地回环端口和私有证据目录。`tools/check_wp03_counter.py` 只消费本次正常宿主回执和真实持久化导出，按冻结的 60 个长度、5 臂和比较规则独立复算两批结果。 [WP-03 Studio 对账](wp03-studio-acceptance.md)

```sh
python3 tools/check_wp03_counter.py "$OUT/persistence.json" "$OUT/mechanism.json" > "$OUT/recomputed.json"
cmp "$OUT/mechanism.json" "$OUT/replay.json"
cmp "$OUT/persistence.json" "$OUT/replayed-persistence.json"
docker exec -i "$CONTAINER" python - "$PROJECT" "$CANDIDATE" "$MANIFEST" "$FINDING" \
  < tools/check_wp03_authority.py > "$OUT/authority.json"
```

取正常宿主回执中的 `manifest_ref` 和 `finding_ref` 作为 `MANIFEST`、`FINDING`。重放后再跑权限与账本核查，逐字比较两个导出。在独立的实库 verify 环境使用候选源码和锁定依赖。将 C 的 `tools` 目录只读挂到容器 `/checks`，在候选目录运行下列检查。探针接到 A 原有四个分支用例，在生产执行入口前从第二个数据库连接读已提交的调用和预留事实，再检查原有失败处理与重放。

```sh
PYTHONPATH="/checks${PYTHONPATH:+:$PYTHONPATH}" python -m pytest -p probe_wp03_dispatch -q \
  tests/unit/test_counter_experiment.py tests/integration/test_counter_intervention.py
python -m pytest -q tests/unit/test_hypothesis_engine.py \
  tests/integration/test_research.py::test_equivalent_requirements_and_formal_method_gaps \
  tests/integration/test_authority.py::test_permissions_scope_clock_versions_and_replay \
  tests/integration/test_budget.py::test_unknown_survives_close_and_reconciles_once \
  tests/integration/test_lease_recovery.py::test_recover_replay_and_new_generation
```

## 初次实测

| 检查 | 结果 |
| --- | --- |
| WP-02 候选、保留审核、五臂冻结、有效分母、竞争及恢复 | PASS。冻结 Manifest `a461dd53-723d-47c8-b41b-bac9aa6e5237`。每批分配和收到均为 150 臂、30 个不同长度，两个批次长度互不重叠且超出公开输入 1、2。完整、负对照、恢复各命中 30/30，移除及竞争臂各命中主要预测 0/30，竞争臂落在冻结的竞争预测中。 |
| 事前效果和范围 | PASS。按已登记阈值复算，两批差值均为 1.0，区间均为 `[0.5040914429646035, 1.0]`。私有 `support` 判断版本 `087794ba-bd03-46be-b642-625c9b14b4ac` 只覆盖冻结的合成长度 3–62。 |
| PG 精确版本和 S3 字节 | PASS。本地运行导出 10 个科研版本、2 份回执、4 个指定 S3 对象版本。每个对象的 SHA-256 和字节数与持久记录一致。 |
| 宿主幂等重放 | PASS。命令回执、PG/S3 导出及许可和账本导出在重放前后各自逐字一致，保留 2 条调用、2 条计量行和 2 份回执。 |
| 许可、预算、独立打分与确认 | PASS。两条编译意图指向精确批准模板、方法和冻结 Manifest。持久化 DAG 的复验步骤依赖主批成功。两条不同许可均为 `CONSUMED`，两条任务均为 `ACCEPTED`。每批结算 150 个动作，访问次数为 4800、4950。正常程序、复验执行者、评分者与判断者各有独立宿主身份和团队。评分者每批获选公开源、代码快照及本批受限结果，读取另一批的结果被拒绝。精确 `finding_ref` 为独立判断者写入，正式判断记录为 0。 |
| 真实浏览器 | PASS。Chrome `158.0.8127.108` 通过正常研究导航打开精确实验方案、假设与审查、冻结 Manifest、两份运行回执和精确判断。退出、刷新和无效码拒绝通过。共保存 6 张截图。 |
| 零效应、混淆、竞争未区分、缺样本、事后改判据、重复计算 | PASS。运行 `test_counter_experiment.py`，覆盖零效应挑战、混淆和缺样本未定、恢复失败、拒绝未分配观察、分析代码摘要或阈值变更及相同数据复算。 |
| 预算不足、资源预留、执行失败、丢失投递 | PASS。预算仅 149 动作时无许可、调用或计量。另一个数据库连接在子进程前读到唯一调用及 150 动作、4800/4950 访问的最大预留。成功的两批各执行一次。丢失投递重试未重跑首批。模拟子进程失败后仅保留 1 次调用，150 动作和 4800 访问仍是未知，两批各保留 150 个计划臂、0 实测、0 有效单位，无材料计量或正式费用结算。 |
| 数据泄露和跨授权 | PASS。实际子进程输入只有 30 条本批分配，环境为空。独立评分授权核对、反向读取拒绝、结果授权撤销和研究者无结果授权均实测。另跑真实 PG 的项目权限、旧租约与重放检查。 |
| 缺方法与迁移兼容 | PASS。共享编译守卫在正式方法缺失时等待，WP-02 候选引擎在缺方法时等待。已实测 m020 空历史往返和 m021 有调用历史时拒绝退迁。 |
| 合入后的完整三阶段及正式操作者 Preview | PASS，见下节。双 slot 回退须待当前 PR 的下一候选通过同一 Gate。 |

带执行边界探针的 WP-03 回归 7/7，补充权限、恢复、预算与引擎用例 12/12。实库验证使用 D 盘独占 ext4 后端。启动首次因 Docker 默认地址池已满而失败，使用独立 Preview IPAM 分配后通过。浏览器临时目录和验收工件位于 D 盘。

初次原始证据在执行者工作区 `.local/wp03c/6e66055-003c4dc/`。其中 `local-build.json`、`mechanism.json`、`persistence.json`、`replayed-persistence.json`、`authority.json`、`authority-replay.json`、`recomputed.json`、`dispatch-probe.log`、`supporting-negatives.log` 和 `browser/browser.json` 保存候选绑定、执行、精确持久化、重放、复算、负例和截图索引。两份持久化导出同为 SHA-256 `0c2a9272d3de9e0a1b4ef477c26bdf7f332fccb6b649f54c8a01b87eac03e1a9`，浏览器索引为 `6fab6f3247d91846cd86d23b50418e45df4e6305a62ecca61b7ff823cadbd3c3`。私有凭据留在自有 slot，本报告提交可复跑步骤及合成验收摘要。

## 同步后的组合核对

#82 合入 `73a710070743e8900542829b680bd21c8c2ec510` 后，独立获取 #81 的 `refs/pull/81/merge`。候选 `0bca0edb5a9bab9cdce9851b930c575fa678d8b9` 的两个父提交为该基线和 B `d0df3cd48920420485ba0dfb3af330bfd9802185`，树为 `fbecd38c13cc98624fbfd59fc57c072ab2f9c152`。相对此前独立复验树 `87d25da66774577add00c12cd86d08bd8bc3d9c8`，唯一变化为 `tests/unit/test_private_preview.py` 增加 68 行，保留 WP-01、WP-02、WP-03 的引导路由用例。独立使用同步后的测试源码执行该文件，30/30 PASS。运行时、迁移、浏览器和操作者代码对应该树的初次实测数据。正式候选仍按本 PR 的 Gate、部署、独立项目和回退证据登记。

#81 合入后的主干 `4b616688cb700124e49ba9443eec326ec5fa4aff` 与其 GitHub CI 候选的树完全一致。#83 同步该主干后，相对主干仅包含本报告与三个验收工具。 [#81 Gate](https://github.com/Rowe1104/Eureka/actions/runs/47849183604) [主干 Contract validation](https://github.com/Rowe1104/Eureka/actions/runs/47850705639)

## 首个正式候选

[#83 Gate 47851475832](https://github.com/Rowe1104/Eureka/actions/runs/47851475832) attempt 1 的源 `c919853db51cb04acdd6bfcd540f56f8f7344eae`、基线 `4b616688cb700124e49ba9443eec326ec5fa4aff`、实测候选 `a5294f15e7cecbf5bc8cccaa3d021e0fc5bd1bc8` 一致。Gate 为 `passed=true`、`head_only=false`。Compose 的 `empty`、`write`、`persisted` 各执行栈绑定用例 16/16 PASS，`write-1` 至 `write-3` 和四个科学合成场景均 PASS。

以 `sync --pr 83 --run 47851475832 --work-package WP-03 --port 19623` 启动独立项目 `2176306b-cdd0-5a08-829b-19ea29031828`，Compose 项目 `eureka-preview-83-a5294f15e7ce-3f693d9a`。核对 `m021_counter_runs`、ARP 1.0.0、运行时 `sha256:5ec3100f5614813858dbb333568fad3454deb0976abecc5b9bab8950745256a4` 和 Web `sha256:37c9f718b8f09a131c8e29d36e1db65ab70fdbfc112fed1ab468c08f558e2e85`。前两次工程镜像构建发生 GHCR 匿名令牌 TLS 超时，失败 slot 自动移除。第三次先获取固定基础镜像并向工程构建客户端传入宿主已有代理，正常操作者完成数据迁移与 Compose 启动。

`mechanism`、PG/S3 精确版本、授权投影、两次回执与账本对账、Chrome 浏览器均 PASS。两批各实测 150 臂、30 独立单位，效应与区间和初次独立复算一致。精确判断版本为 `9981d0c7-2f55-4fcd-b741-9ef69a32162a`。首次与重放的 PG/S3 导出 SHA-256 均为 `b9834e4a8aa0d478222eff9043e803b1992e09b4ac4ec3d8d011251ff398ad95`，浏览器索引摘要为 `ab10aea47bdc602ee5684297d1900c1a89e7c39a2395b3f5c6c993cd66f640fc`。原始证据在执行者的 `.local/wp03c/official/a5294f15e7cecbf5bc8cccaa3d021e0fc5bd1bc8/`。保留此已验证 slot 供同 PR 的下一候选执行回退。下一候选的证据与最终 head 对账放在 [#83](https://github.com/Rowe1104/Eureka/pull/83) 的验收回执。
