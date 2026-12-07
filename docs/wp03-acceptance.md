# WP-03 私有离线整包验收

切片 C 依据[开发计划 §4、§8](03-无人值守开发计划.md)及[科研规范 §3–5、§7](02-无人值守科研架构.md)，复用 DEV-009/012/013/015/016/025/027/028 的材料、编译、许可、确认、主张、读取和恢复入口。本轮为可干预合成程序的独立工程复验。输入从 [WP-02 公开合成观测](wp02-acceptance.md)开始。真实科研、独立真人、正式留出及 C1/C2/G0-D 均未运行。模型调用和新增科研费用均为 0。

## 版本和独立运行

派发基线为 `b93f476983f375baa32c394df31e78c937e0af61`，主干 Contract validation [47834864662](https://github.com/Rowe1104/Eureka/actions/runs/47834864662) 成功。最初指定的 A `016b630df232bfb5ed3f5dad1dd91b07f92ef111`、B `28502438ae292b153fd0d2ec896b04b1027bfc0c` 和当时远端 B `567a1ff80a273cf0cc60f19e73393f7af376748f` 对象均存在。最初两个指定提交的公共祖先为派发基线，`git merge-tree --write-tree` 复算为 `85140cc491ed8b30b594d48670516120123d8e09`。B 的旧运行仅作入口参考。

实际本地复验使用 [#82](https://github.com/Rowe1104/Eureka/pull/82) A `6e66055176c88106032d45d1e15fae28f8f32486` 与 [#81](https://github.com/Rowe1104/Eureka/pull/81) B `003c4dc167605306588a43cb361d24f600bd6cb1` 的组合树 `87d25da66774577add00c12cd86d08bd8bc3d9c8`。本地组合提交 `1a885050378be806705eb089b807c76b9528edd8` 的两个父提交即上述 A 和 B。2026-12-07 在回环端口 `19613` 使用正常 Preview 容器和独立引导项目 `53472115-654e-556a-8e3f-14c6a34d2e3f`、Compose 项目 `eureka-wp03c-339b1845-af8`、全新数据库和对象存储卷及浏览器访问码。迁移 `m021_counter_runs`，ARP 1.0.0。运行时镜像 ID 为 `sha256:922f5e22ccfec06a8e2e94d9a554460f92861cf5fb83c9f8f0aa563dc2d69906`，Studio 镜像 ID 为 `sha256:0f605649049a60276945d71f934f76ea45a439891e10db621a2ff4e62d0e819c`。正式 Preview 候选及回退证据待两项前置合入后登记。

## 复跑

从同时包含切片 A、B 且完整 Gate 成功的选定 PR 取 tested SHA，使用切片 B 对账手册中的 `sync`、`mechanism`、PG/S3 导出和浏览器命令。保持 Preview、Development 和 Research 的项目、凭据及可写卷隔离。记录 run/attempt、源 SHA、基线 SHA、实测 SHA、镜像和实际协议迁移。独立核对时用全新 slot、本地回环端口和私有证据目录。`tools/check_wp03_counter.py` 只消费本次正常宿主回执和真实持久化导出，按冻结的 60 个长度、5 臂和比较规则独立复算两批结果。 [WP-03 Studio 对账](https://github.com/Rowe1104/Eureka/blob/003c4dc167605306588a43cb361d24f600bd6cb1/docs/wp03-studio-acceptance.md)

```sh
python3 tools/check_wp03_counter.py "$OUT/persistence.json" "$OUT/mechanism.json" > "$OUT/recomputed.json"
cmp "$OUT/mechanism.json" "$OUT/replay.json"
cmp "$OUT/persistence.json" "$OUT/replayed-persistence.json"
```

## 初次实测

| 检查 | 结果 |
| --- | --- |
| WP-02 候选、保留审核、五臂冻结、有效分母、竞争及恢复 | PASS。冻结 Manifest `a461dd53-723d-47c8-b41b-bac9aa6e5237`。每批分配和收到均为 150 臂、30 个不同长度，两个批次长度互不重叠且超出公开输入 1、2。完整、负对照、恢复各命中 30/30，移除及竞争臂各命中主要预测 0/30，竞争臂落在冻结的竞争预测中。 |
| 事前效果和范围 | PASS。按已登记阈值复算，两批差值均为 1.0，区间均为 `[0.5040914429646035, 1.0]`。私有 `support` 判断版本 `087794ba-bd03-46be-b642-625c9b14b4ac` 只覆盖冻结的合成长度 3–62。 |
| PG 精确版本和 S3 字节 | PASS。本地运行导出 10 个科研版本、2 份回执、4 个指定 S3 对象版本。每个对象的 SHA-256 和字节数与持久记录一致。 |
| 宿主幂等重放 | PASS。两次命令回执及两次 PG/S3 导出各自逐字一致。 |
| 真实浏览器 | PASS。Chrome 通过正常研究导航打开精确实验方案、假设与审查、冻结 Manifest、两份运行回执和精确判断；退出、刷新和无效码拒绝通过。 |
| 许可、结算、授予材料及计划负例 | 复查进行中。 |
| 合入后完整三阶段 Actions、正式操作者 Preview 及回退 | NOT RUN。等待 A/B 合入。 |

原始证据目录为执行者工作区 `.local/wp03c/6e66055-003c4dc/`。`local-build.json`、`mechanism.json`、`persistence.json`、`replay.json`、`replayed-persistence.json` 和 `browser/browser.json` 分别保存候选绑定、执行、持久化核对、重放和真实浏览器截图索引。私有凭据留在自有 slot，本报告仅提交可复跑步骤及合成验收摘要。
