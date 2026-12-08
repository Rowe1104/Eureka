# WP-04 包级验收

本切片建立只读对账工具和独立验收口径，对应 DEV-007/008/013/015/027/028、TC-02/03/07–10/35。当前[协议 1.2.0](research-protocols/wp04-bounded-1.2.0.md)及[空白独立审查回执](research-protocols/wp04-review-form-1.2.0.md)按宿主仅向 Orca 提交一轮 Codex 科研任务计量。研究材料包括[同一排序程序的新条件候选](research-protocols/wp04-bounded-1.1.0.md)和[开发暴露清单](research-protocols/wp04-exposure-1.1.0.md)。实际分配、出站材料、逐轮凭证和原始运行记录由私有角色保管。正式科研出口要求见[开发计划 §5](03-无人值守开发计划.md#5-wp-04-真实自主科研闭环)。

## 可以独立重复的检查

负责人在 e1548 选择 B，仅批准同一排序程序的开发域工程准备。C2、正式生成封存和解封仍须分别批准。[原决定草案 0.1](research-protocols/wp04-first-holdout-decision-0.1.md)

在工程依赖环境中运行以下命令。第一个命令只执行公开开发例和冻结对象；第二个消费操作者从两个独立入口采得的私有 JSON。运行前绑定实际 Gate 候选、同一 Preview 项目、目标和运行，待记录静止后取全量快照。

```sh
python -m pytest -q tests/unit/test_wp04_history.py tests/unit/test_bounded_study.py
PYTHONPATH=src python tools/check_wp04_history.py "$OUT/postgres.json" "$OUT/studio.json"
```

对 e1529 的产品运行，两份历史还要为每个版本取真实 `recorded_at`。先核查完整授权窗内全部项目的 PG 预留/命令与实际出站提交清单，再将授权记录、出口日志及 Orca 原始回执独立整理为第三份 JSON。运行 `python tools/check_wp04_history.py "$OUT/postgres.json" "$OUT/studio.json" --orca-evidence "$OUT/orca.json"`。其中 `submit_attempts` 是每次 Eureka 实际向 Orca 提交的时间戳（含重发），完整日志中没有提交用空列表，未取得日志用 null。另取 `run_ref`、`request_ref`、实际传输原文的 `request_sha256` / `response_sha256`、`confirmed_submissions`、`actual_model`、`orca_session_ref`、`orca_terminal_ref`、`thread_ref`、`turn_ref`、`ended_at`、`stop_outcome`、独立从已核摘要回答提取的 `proposal` 及完整 `usage`。字段不可见保留 null。不能从 PG 复制这份凭证。协议 1.2 的后台请求数和整轮用量只在最终态列一次。工具核对实际观测与事前提案、判词，独立核对原文摘要及实际执行仍由操作者签收。缺少独立日志时只报告已核查的投影字段。

两份输入均含 `candidate_sha`、`project_id`、`goal_ref`、`run_ref` 和 `records`。从真实 PG 的项目/目标版本表独立读取该 run 的全部 context_manifest，每条记录取 `version_ref` 和 `payload.bounded_study`（后者放入同名字段）。Studio 通过已登录浏览器的授权读取入口取同项目、同目标全部页，保留同一 run 的版本。分别核对页尾、总数和数据库事务快照，排除读取中状态改变的情形。两份文件均限定至该 run，不能通过复制第一份生成第二份。

完整对账应一并导出每个版本的 `recorded_at`。旧 @1 的有效提案和干预测量须有可核实的授权、已用次数、截止时刻及记录时间；到期后的用量只允许以等待回执对账。按已送出的唯一请求计数，明确未发送和原键补结算均不新增占额。共享总表的全项目核查仍须读取本次专用 PG 账本。

实际 @2 运行从同一目标下的 @1 产品等待版本延续。两份输入另取这个确切版本为 `predecessor`（结构同单条 record），保留首个 @2 事件的原始 `previous_version_ref`。校验目标派生的两个运行标识、旧版阻断等待及其与新版首条的直接链接。跨运行的前序记录不计入本轮请求、观测或问题分母。

工具按前序精确版本重建历史，核对范围、唯一版本和每笔判断的事前预测/实际条件/判词，区分初始读数、执行判断、候选、等待以及两种渠道的已结算、未发送、仍未知请求。未知请求按原键获得可信结算后，未决数减一，已结算数加一，`reconciled` 标记其中经对账的子集。同一笔结算不能再入账。相同试验的重算、替身请求和重复事件不增加独立科学单位。两份历史相同只能证明投影一致；还需从源头查验 S3 字节、实际执行与渠道回执。

## 现场核查记录

| 场景 | 操作与独立证据 |
| --- | --- |
| 正常宿主和真实程序 | 仅输入获准的上层目标，启动正常 Worker/Recovery。记录触发事件、前序结果、决策原因、命令、试验及精确来源版本。观察者不逐项推动。逐笔核对实际程序执行，并分别记录初始/干预执行数和唯一输入条件数。 |
| 渠道和等待 | 在未核实零新增费用时，证明发出前持久停止、零产品请求、零相应 tokens，有原因及重启条件。工程替身可演练结果驱动转向和无候选等待。独立科研渠道核查另需获准的真实回执及用量；未知记未知。 |
| 并发、重投、断线与重启 | 同一事件由两个消费者并发处理，模拟提交后丢失响应和重复投递，再重启正常宿主。比较两次独立 PG 读取中的调用键、版本、前序链、业务效果、预算分录及 Outbox。测试应观察到同键至多一次派发/结算，已生效结果可追溯。 |
| 撤权、时间与额度 | 使用隔离工程身份在认领前及运行中撤权，推进到截止时间或耗尽预算。以 PG、工程渠道计数器和正常宿主持久等待共同确认不能继续派发或扩额。核对撤权后的授权读取。 |
| 已发但超时或计费未知 | 从独立连接在工程调用之前读取已提交预留，注入丢失回执/超时，恢复并重投。须仍保留最大敞口，无重复派发且无伪造结算，可信回执按原键至多结算一次。 |
| 存储、授权和浏览器 | 在本次新建的隔离 PG/S3 中记录候选、迁移、协议和项目。由 PG 精确版本定位 S3 对象，按物理版本回读字节、长度和摘要；枚举空集合须有依据。浏览器正常登录→目标→运行→事件→下一轮或等待→成本，核对精确版本；保存实际截图、浏览器版本、投影与 PG 核对结果以及退出/跨项目拒绝。 |
| 更新与回退 | 依运行手册部署选定候选，分别记录 tested SHA、镜像、卷、项目和端口。双 slot 回退后从旧卷复核旧项目、版本、S3 字节和只读权限，再恢复原候选。各次运行前后读 Linux 与 VHDX 宿主盘容量，按本次运行身份清理。 |

逐场景记录 PASS / FAIL / NOT RUN、观察值、分母、时间、候选和证据路径。公开开发对象只有 15 种长度和三种顺序，开发测试枚举全部 45 个条件。开发演练和已见输入只能用于工程对账。在独立程序行为、产品模型回执、封存和独立评判分别取得实际证据前，保留对应项待测。Preview 启停、更新及回退沿用[开发环境指南](development.md)。

对已通过正式 Gate 的指定候选执行 `python3 tools/private_preview.py sync --pr "$PR" --run "$RUN" --work-package WP-04 --port "$PORT"`。每个新 slot 的引导仅安装上层目标和有界对象，正常 study 服务随该 slot 启停。登录后从“研究 → 科研基础”打开目标并核对观测与等待。这个零产品提交的 Preview 使用自己的数据卷，实际 C1 回执及账号不导入 Preview。

## 冻结接口上的工程基线

工程基线 `e18621019fc6f51f6af00e988ad1d0af51b926a6`，验收工具首版 `d47da402a563b134c03b28c308ac0a9e2296a6fa`。18 个定向用例通过，其中已有小程序用例实际遍历 45/45 个合法条件。独立临时栈 `eureka-wp04c-376378f47a` 在 PostgreSQL 16.16 与 S3 兼容的 SeaweedFS 4.56 上通过 12 个既有底层回归，包括并发抢占最后的额度、提交后丢失响应与并发重启、撤权与同键对账、未知占额、租约换代及 S3 授权边界。执行命令如下。上述证据不覆盖后续 WP-04 宿主集成。

```sh
python -m pytest -q \
  tests/integration/test_events.py::test_crash_between_consume_and_ack_and_concurrent_restart \
  tests/integration/test_authority.py::test_durable_revocation_and_same_id_reconciliation \
  tests/integration/test_budget.py::test_two_claims_for_last_units \
  tests/integration/test_budget.py::test_unknown_survives_close_and_reconciles_once \
  tests/integration/test_lease_recovery.py::test_recover_replay_and_new_generation \
  tests/integration/test_materials.py::test_project_source_and_hidden_boundaries \
  tests/integration/test_materials.py::test_revoke_during_object_io
```

测试使用新数据库、对象卷、本次生成的临时凭据和内部网络，未映射宿主端口。启动/退出时 Linux 可用字节分别为 971503824896 / 971454812160，承载 VHDX 的 C 盘为 41658687488 / 41658281984，工作区 D 盘为 263208443904 / 263208390656。首次临时运行的标识被 YAML 当作科学记数法，12 个用例在夹具初始化即报错；为标识加引号后以全新栈重测。两个栈的容器、卷、网络及 IPAM 预留均已按项目清理。

## 首次零产品提交的宿主与 Studio 联调

开发组合提交 `5e63af6ca7ce2b523f7ed922f43594f7b00a5168` 的两个父提交为宿主 `3c9c9026703360b247103adf156be35c525935b5` 和 Studio `8c21ad3333f6ed28f013bec2ef50629466667f4e`，源码树 `3a8081a58adac1579e119a578204e126f10597ef`。本次基于历史 @1 工程路径，正常产品入口尚无传输实现。使用两个候选的原 Dockerfile 构建，启动新私有项目 PG、S3 与拒绝账本。迁移 m022，ARP 1.0。运行 ID `eureka-wp04c-studio-c404e80ddd`，回环端口 19685。宿主只收到上层目标，bootstrap 使用 `--bounded-goal`，由 Worker、Recovery、private-study 自动推进。

| 实测项目 | 结果 |
| --- | --- |
| 正常程序与持久等待 | 初始读数 2 条，后继状态 `product_coverage_unavailable`。产品已发送 0、未发送回执 1、该未发送请求输入/输出 tokens 0/0、新增费用 0；工程表中调用、预留和结算各 0。产品全局已用额度未知。科研问题 0、实际干预 0。 |
| 独立 PG/S3 与浏览器 | PG 读取同一运行的 2 个 context 版本，按授权的物理 S3 版本回读程序快照 1160 字节，SHA-256 为 `45984d76d5be38e1ec0538c6ef8d180264983b19b2fb37a9d931836825326097`。Chrome 158.0.8127.108 登录私有 Studio，打开获准目标，沿“初始观测→后继等待”核查实际读数、原因、未发送与费用。浏览器实际收到的完整目标页与 PG 对账，后续轮询、退出、刷新及无效访问码拒绝通过。 |
| 重启和重放 | 重启本项目 Worker 与 private-study，按原项目再读宿主。两个正常入口回执逐字一致，PG/S3 前后完整导出的 SHA-256 同为 `9ae3c0f7574cf879be34ac7e2377d61ec137bcfd8a0737e08b5d694bc3717e83`。 |
| 实库工程替身 | 另起 `eureka-wp04c-0d2501b972`，以同一组合源码执行 `tests/integration/test_bounded_host.py`，并发重放、计费未知后原键查询、共享 30 分钟截止及撤权 4/4 PASS。工程回归中的 8 次替身结算仅反映 @1。首轮测试容器缺少公开契约目录，收集失败；只读挂载候选的 docs 后通过。 |
| 本轮未测 | @2 一轮授权的真实提交与独立回执、真实回答到干预、独立科研评判、正式留出、最终 Gate 候选和双 slot 回退。 |

两种镜像的 ID 分别为 `sha256:61f4cfca37ce5fd86abc8a651519f06ac1cc554e49c65e2c6bef6bcf61b27c8f` 和 `sha256:966339bd11dd82e1122b43086be5a1e6fc7bffe7e3c64955c4edc5f963a6be14`。私有原始记录位于执行者工作区 `.local/wp04c-130/combo-3c9c902-8c21ad3/`，含启动命令、PG 与浏览器分别采集的 JSON、三张真实截图及重启回执。测试前 Linux/C/D 盘可用字节为 971503271936 / 41696116736 / 263208087552，退出后为 969377411072 / 41663655936 / 263186325504。已按本次项目身份移除容器、数据卷、网络、IPAM 预留、凭据及两个临时镜像标签，私有证据保留。

两轮开发域研究的开窗、角色、出站和结果驱动核查见[协议 1.3.0](research-protocols/wp04-two-rounds-1.3.0.md)。

## 两轮研究的独立取证

在私有目录保存证据，从本机 Orca 直接导出 Item 的决定和后续事件至当前页尾。分页时核对连续游标与最终事件；提取器按事件顺序消费合并后的完整导出。开测前审阅问题的完整 `data`，用排序键、紧凑分隔符、UTF-8 Unicode 原文的 JSON 固定 SHA-256，记下同意选项的确切文字。核对 Owner 原始答复、协调方私有副本与后续撤权。协调方签发许可后，在同一个 Item 的评论单列 `c2-approval.json SHA-256=<64 位小写十六进制>`。新目标、账户及候选从实际部署独立取值。

```sh
python tools/check_sort_owner_source.py "$OUT/item.json" "$OUT/owner-source.json" \
  --question-sha256 "$QUESTION_SHA256" --affirmative-option "$OPTION"
python tools/check_sort_owner_source.py "$OUT/item.json" "$OUT/owner-source.json" \
  --question-sha256 "$QUESTION_SHA256" --affirmative-option "$OPTION" \
  --binding "$OUT/c2-approval.json" "$OUT/deployment.json" "$OUT/goal.utf8"
python tools/check_sort_native_turn.py "$ROLLOUT" --thread "$THREAD" --turn "$TURN" --workspace "$NEUTRAL"
PYTHONPATH=src python -m tools.check_sort_rounds "$OUT/pg.json" "$OUT/studio.json" \
  "$OUT/program-readback" "$NEUTRAL" "$JOURNAL_ROOT" "$ROLLOUT1" "$ROLLOUT2"
```

- `deployment.json` 含部署实取的 `candidate/project/goal/account_ref/runtime_image/client_sha256` 和 PG 首次开窗的 `opened_at/deadline`。目标文件按数据库字符串编码，保留确切字节。源决定核对通过只表示该事件在导出时真实存在。执行方仍须在每个权限使用点核对实时撤回、期限、隔离和限额。
- 独立审计者在停止写入后从 PG 按项目、目标及运行取全部版本，按 revision 升序，导出 `ref/at/transaction/study`。事务证据可用同一只读快照中每行的 PostgreSQL `xmin::text`，配合实际正常宿主代码及命令时间线验证冻结、预留和测量分属已提交事务。根字段为 `project/goal/run_ref/candidate/baseline_ref/goal_text/records/source`，最后一项从已授权来源取 `id/version/sha256`。独立回读指定物理版本的程序字节，并核对其与实际部署代码的关系。
- 在正常浏览器的获准目标页读取全部页，保存截图、页尾和对账时刻，导出同一 `project/goal/run_ref/candidate` 及按相同顺序排列的 `records`，每条为 `ref/study`。保留最初的浏览器响应和 PG 快照以核查各自来源。独立收集正常出口两轮 SQLite journal（只读事务）、进程回执与确切线程的原生 rollout；从授权窗内全项目账本检查额外的运行、预留、提交、干预及未决事项。
- 完整两轮核对工具比较原生回答、真实消息的数据段、冻结与干预版本、物理程序摘要、读数、判词和计量。审计者另查完整出站指令及工具声明/实际调用，确认第二轮理由是否解释了首轮结果如何影响所选新干预，并登记操作者、人工运维和科学分母。程序输出只给技术匹配结果。中断、未答、未知或等待的运行，保存原始分母和最后可核环节，按协议逐项报告。
