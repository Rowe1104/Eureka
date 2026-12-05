# DEV-025 · Essence 私有 Web 首版

原工作台的接口、角色、测试及历史浏览器记录见 [DEV-025-Web工作台](DEV-025-Web工作台.md)。本次在 #31 原提交 `11fdc634` 上合入 `main@249601b9`，整合提交为 `8991edd9`。界面以设计 23–25 和两个 Essence HTML 原型为依据。公开外观仅供私有宿主使用。

## 逐页复核

进入 `/` 可浏览公开外观。进入 `/studio` 后，宿主验证访问码并决定起始页。以下视图均经同源 `POST /workspace` 绑定到当前身份、项目和已批准的服务。私有详情引用和游标只在内存中保存。表中截图前缀对应私有目录的 `-1440.png`、`-390.png` 及同名可访问性树。原型实拍以 `reference-` 开头。

| 页面及截图前缀 | 浏览器路径、授权接口及可见结果 | 与参考设计的差异 |
| --- | --- | --- |
| public-home | 首页 → Explore / Methods；暂停或恢复线条 | 保留大标题、线簇和首屏底栏，以私有预览状态替换原型演示说明 |
| public-explore | 首页 → Explore；公开投影未接入时显示空态 | 省去示意图和无记录可操作的图表切换 |
| public-discoveries | Discoveries → Methods；未接入公开记录 | 保留编辑式标题及分隔线，移除样例判断和详情链接 |
| public-research | Research → Methods；未接入公开研究方向 | 移除示例方向与样例详情 |
| public-methods | Methods → Research；展示冻结条件、反例、独立复验 | 使用静态方法说明 |
| public-network | Network → Participate；说明授权边界 | 移除演示统计 |
| public-participate | Participate → Studio；说明范围、预算及退出方式 | 实际入口指向私有授权流程 |
| public-about | About → Methods；说明科研目的和研究记录 | 保留编辑排版，使用项目使命正文 |
| public-studio | Studio → 输入访问码；entry 在服务端核验当前授权 | 保留原型单栏入口，实际表单只接受当前宿主具名访问码 |
| timeline | Research → timeline → 精确版本；ResearchReads.query / getAuthorizedRecord。participant 5 条、operator 7 条 | 逐版本授权列表与精确记录表替代示例条目 |
| evidence | Research → evidence → 图节点、关系、输入来源引用；query / getAuthorizedRecord。participant 可读 10 行，受限引用不可见，operator 可读同一引用 | 以当前授权页的节点、边和来源生成图谱；移动端可横向查看或切换关系列表 |
| coverage | Research → coverage；query 返回当前权限下的 2 行 | 以实际目标、配置、版本、任务族与窗口生成矩阵 |
| tasks | Tasks → 任务详情 → 返回本页；listTasks / getTask。participant 可见 1 项 | 使用原任务版本、材料及许可字段；详情标题接收键盘焦点 |
| operations | Operations；getProjectOperations 显示就绪、待验及事件水位；participant 被拒 | 使用实际队列指标和水位代替演示仪表 |
| diagnostics | Operations → Tasks & permits；query(diagnostics) 显示 5 条事件、决策和运行账户记录 | 原型 Operations 分区下增加原工作台已有的诊断子视图 |
| budget | Operations → Budget accounts → 账户明细 / 等价表 / 下一页；getProjectBudgetAccounts。operator 同快照 20+4 行，scoped-operator 可见 0 行，participant 被拒 | 逐账户、窗口和单位列明精确额度 9007199254740993，已花 7、占用 6，其中 UNKNOWN 2 |
| governance | Governance → 投影 → 审查 → 批准；previewPublication / recordPublicationReview / publishReviewedJudgment。reviewer 自批被拒，service 被拒，另一 approver 收到真实发布回执 | 使用可核对的字段表、实际投影摘要和人工确认。提交结果未明时锁住输入并沿用原键重试 |

研究列表、图谱、覆盖、任务、诊断、运行及预算的等价表均取当前响应全部字段。治理投影、审查与发布回执逐字段展示。私有记录、主体访问码及原始截图留在授权私有环境，GitHub 仅记录去标识的结果。

## 复验与回退

使用原报告中的 research 和 governance 隔离夹具分别启动项目宿主。两个 Next 生产服务各配置一个 `EUREKA_WORKSPACE_ORIGIN`。公开页只需生产构建。浏览器逐页记录截图、可访问性树及操作断言。原型与实页使用同一浏览器、视口和设备像素比。桌面为 1440×900，移动视口为 390×844，同时检查 320、768、1280 像素下的页面溢出。断言覆盖中英、深浅、键盘、焦点、动效、翻页、表单与命令键、原请求重试和身份边界。截图文件哈希及最终执行结果随候选提交单独归档。

Web 使用 `npm run format:check`、`npm run lint`、`npm run typecheck`、`npm run build` 和 `npm test`。真实依赖定向检查使用 `pytest -q tests/integration/test_web_workspace.py tests/integration/test_research_reads.py`。全量三阶段 Compose 由 Actions 执行。公开投影服务、生产部署、真实模型、真人身份核验、DEV-027 灾难恢复不在本轮实测范围。

需要回退界面时，私有宿主可部署原 #31 工作台构建与配套浏览器入口。需要停用工作台时，移除私有宿主地址配置并停止适配器。研究历史、预算账本和已签署的治理记录由原服务保留。
