# DEV-025 私有科研工作台

基线 `main@9a53e94f69a9a4131721eaf2bc57dfdc81bdf60e`，直接依赖 #26（DEV-024）与 #30（DEV-026）。覆盖 FR-04/05/12、R09、INV-030、SEQ-15、TC-11/12/32 与 MVP-X05。使用私有 E-SIM 数据。

## 在私有开发环境接入

已有项目宿主在其信任边界内用同一项目的 `ResearchReads`、`OfflineARP`、`OfflineEvidence`、`Governance` 创建 `create_workspace(reads, arp, evidence, governance, identities)`。每个 `BrowserIdentity(name, digest(code), bearer)` 对应已登记的具名主体。部署方按人生成高熵随机访问码，通过私密通道分发。ARP 与 staff bearer 只存在宿主。浏览器访问码仅在当前标签页内存中使用，退出或刷新后需重新输入。每次读取、翻页、签署与发布均以对应主体调用原服务。

私有宿主可用 `uvicorn <装配模块>:app --host 127.0.0.1 --port 8250 --no-access-log` 启动。将 Next 进程的 `EUREKA_WORKSPACE_ORIGIN` 设为 `http://127.0.0.1:8250`，在 `apps/web` 执行 `npm ci && npm run build && npm start`。分机私有部署使用受信任的 HTTPS 源。浏览器始终只向当前站点提交，Web 不持有数据库凭据。默认 Compose 无任何已登记的业务主体，访问工作台时报告私有宿主未连接。移除该变量并停止私有适配器即可回退，既有审查、发布与凭据的权威状态由原服务维护。

| 浏览器路径 | 授权入口 | 页面与等价表 |
| --- | --- | --- |
| 研究项目 → 科研时间线 → 版本引用 | ResearchReads.query(timeline)，OfflineEvidence.getAuthorizedRecord | 逐版本的记录时间、替代解释、处置、后续问题、冻结与分母；按精确引用查看授权记录 |
| 主张与证据 → 节点或来源端点；输入回执引用 | query(evidence)，getAuthorizedRecord | 版本节点、有向关系、关系类别、撤回时间；仅显示当前主体可读取的端点 |
| 观测覆盖 | query(coverage) | 目标、对象/版本、任务族、窗口、状态与观测数 |
| 我的任务 → 查看任务详情 | OfflineARP.listTasks/getTask | 参与者获分派的任务、版本、资源和材料范围 |
| 任务与许可；运行看板 | query(diagnostics)，getProjectOperations | 任务事件、许可及逐 Run 账户；就绪、最老秒数、待验、停止原因、缺口与投影水位 |
| 预算账户 → 等价数据表 | getProjectBudgetAccounts | 按账户、单位、范围及窗口列额度、已花、占用和其中 UNKNOWN |
| 发布治理 → 核对公开投影 → 独立审查 → 批准发布 | Governance.previewPublication、recordPublicationReview、publishReviewedJudgment | 查看精确公开内容与摘要、按版本签署审查、以独立审查引用和人工身份提交批准，返回真实回执。提交结果不明时沿用原命令 ID 和原内容 |

研究及预算页提供原游标翻页与重新查询，视图标识使用原服务返回的时间或快照。等价表逐列呈现同一响应中的全部字段。没有授权行显示空状态；无对应事实显示“未提供”；零值原样保留。页面仅提供以上治理流程，其他私有管理命令继续沿用已有管理入口。恢复演练属于 DEV-027。

## 验证

`pytest -q tests/integration/test_web_workspace.py` 在独立真实 PostgreSQL 数据库和 S3 上验证参与者、运营、独立审查、已登记人工批准及非人服务身份，覆盖越权拒绝、受限版本、真实任务与发布幂等。Web 使用锁定的 Node 24.23.0、npm 11.21.3 执行格式、lint、严格类型、构建及双模式 HTTP 检查。浏览器实测记录随 PR 补充。真实外部模型、生产身份核验、公开发布及灾备演练未运行。
