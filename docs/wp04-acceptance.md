# WP-04 包级验收

本切片建立只读对账工具和独立验收口径，对应 DEV-007/008/013/015/027/028、TC-02/03/07–10/35。当前[协议 1.2.0](research-protocols/wp04-bounded-1.2.0.md)及[空白独立审查回执](research-protocols/wp04-review-form-1.2.0.md)按宿主仅向 Orca 提交一轮 Codex 科研任务计量。研究材料包括[同一排序程序的新条件候选](research-protocols/wp04-bounded-1.1.0.md)和[开发暴露清单](research-protocols/wp04-exposure-1.1.0.md)。实际分配、出站材料、逐轮凭证和原始运行记录由私有角色保管。正式科研出口要求见[开发计划 §5](03-无人值守开发计划.md#5-wp-04-真实自主科研闭环)。

## 可以独立重复的检查

在工程依赖环境中运行以下命令。第一个命令只执行公开开发例和冻结对象；第二个消费操作者从两个独立入口采得的私有 JSON。运行前绑定实际 Gate 候选、同一 Preview 项目、目标和运行，待记录静止后取全量快照。

```sh
python -m pytest -q tests/unit/test_wp04_history.py tests/unit/test_bounded_study.py
PYTHONPATH=src python tools/check_wp04_history.py "$OUT/postgres.json" "$OUT/studio.json"
```

两份输入均含 `candidate_sha`、`project_id`、`goal_ref`、`run_ref` 和 `records`。从真实 PG 的项目/目标版本表独立读取该 run 的全部 context_manifest，每条记录取 `version_ref` 和 `payload.bounded_study`（后者放入同名字段）。Studio 通过已登录浏览器的授权读取入口取同项目、同目标全部页，保留同一 run 的版本。分别核对页尾、总数和数据库事务快照，排除读取中状态改变的情形。两份文件均限定至该 run，不能通过复制第一份生成第二份。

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
