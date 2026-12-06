# Eureka Web — 全站页面设计与 Codex 实施交接

本文件从 [23 信息架构](23-Web总体架构与功能设计.md) 和 [24 Essence 规范](24-Web视觉与交互规范.md) 落地到页面级方案。主视觉沿用已确认的 [首页与 Explore](web-essence/essence-observatory.html)，全站其他页面通过 [内页交互参考](web-essence/essence-pages.html) 统一展示。原型是设计参考、全部演示数据与操作均为虚构，不是后端或验收证据。

## 1. 公共站点页面

| 页面 | 首屏 / 主要区域 | 交互与状态 | 移动端 |
| --- | --- | --- | --- |
| Home | 顶栏；左侧使命大标题、说明、Explore 主 CTA；右侧极细抽象曲线；底部预览标识与暂停；滚动至已发布发现、研究方法、参与、关于 | 首页进入 Explore、点击已发布记录、参与说明；无公开成果时用明确空态而非演示数字 | 先标题与入口，曲线后置，导航折叠 |
| Explore | 顶部范围标题、图/时间线/等价表选择；中央图谱；边侧图例和可收起详情；底部时间或快照 | 选择节点→精确详情、关系与来源；筛选、缩放/复位、表格键盘选中、真实历史时刻切换；无公开数据时提示未开放或无公开记录 | 单列标题+工具；画布、列表和详情互换，不叠盖关键信息 |
| Discoveries list | “Research findings” 编辑式标题、解释当前不是 AGI 证明；状态/版本/时间筛选，列表按获准记录 | 点击进入精确公开判断版本；可查更正/撤回提示；无数据为空态 | 筛选收起，列表单列 |
| Discovery detail | 判断标题、支持/挑战/不确定状态与发布版本；摘要/适用范围；证据、方法、分母、独立单位、反例、限制；来源与历史 | 追溯获准来源及精确版本；不可比/信息未披露时明示；更正指向新版本；撤回内容不再展示 | 阅读列单列，目录可折叠 |
| Research list | “Questions worth testing” 标题、研究方向列表，已发布进展（若有） | 进入方向详情、方法和探索视图；未知进展显示未知 | 单列列表，标题与简介优先 |
| Research detail | 研究问题、为何值得验证、当前公开适用条件、竞争解释、公开判断与方法 | 仅展示获准数据；引导到 Discoveries 和方法，不把研究活动当发现 | 文本优先，图为辅助 |
| Methods | 方法论、证据层次、冻结/盲测/反证/独立复验的公开说明，公开协议版本 | 展开解释、链接已公开协议；不公开私有评分器/种子/真值 | 单列阅读 |
| Network | “A network for inquiry” 简介，执行器模式、参与约束、真实获准聚合（如果存在） | 查看参与方式和退出机制；不展示假在线人数/地图 | 单列流程 |
| Participate | 一次/限时模式、身份/工具/数据/目的地/预算/退出边界，进入授权入口 | 先说明后进入私有同源授权；没有 C1/C2 或可用真实入口则只说明，不能收集秘密或暗示已授权 | 表单/说明单列 |
| About | 项目使命、不训练模型、不预设 AGI 结论、科学与开放治理原则、版本与联系/项目来源（经批准） | 跳转研究、方法、参与；不编造合作方和里程碑 | 单列阅读 |
| Studio entry | 单色字标、私有项目说明、访问码表单、连接状态、回公共首页 | 使用 DEV-025 entry；失败/过期/未连接/权限拒绝；真实 session landing；不在公共页面收集密钥 | 内容居中且键盘可达 |

公共页面的静态介绍与视觉实现可先在私有环境完成。真实 Discoveries/Research/Explore 聚合、公开网络指标、公开索引/缓存、开放注册和真实接入属于 DEV-031 / 对应授权范围；没有批准或接口时仅展示静态说明/诚实空态。公开投影应单独实现和验收，不能沿用私有数据的客户端过滤。

## 2. Studio 设计（完整产品形态）

Studio 与公众页面共用字体、颜色、顶部品牌和导航样式。顶部显示项目上下文、当前身份、退出及返回公开站点；第二层仅在需要时提供当前工作区的视图切换，避免 11 个常驻管理菜单。桌面列表/图谱与详情并列，窄屏改为单列、返回/抽屉。优先显示研究内容而非大量统计卡片。

| 页面/视图 | 页面布局与关键字段 | 数据、交互及实现优先级 |
| --- | --- | --- |
| Studio overview | 当前项目、角色授权的入口、研究时间线或合法 landing；最新记录与未解决问题（只有真实数据） | A：entry + 现有合法 landing，不能预取无权运营数据 |
| Timeline | 标题、范围/快照条、按版本时间排列的记录、摘要/替代解释/处置/后续问题、判断与独立单位、详情与等价表 | A：timeline、record；原游标/重新查询、授权记录详情；可见字段完整保留 |
| Evidence / Explorer | 图谱/关系列表、节点和边类型、源/目标精确版本、撤回状态、详情/等价表；来源输入仅限已知合法引用 | A：evidence、record；先渲染现有关系表，再做 SVG/DOM 关系图，不需要新 API；图中不能猜测隐藏节点 |
| Coverage | 目标×配置×对象版本×任务族为行，授权窗口为列；每格状态及观测数；实际窗口/单位/快照 | A：coverage；保留“本页无记录”、零、未提供差别；等价表 |
| My tasks | 任务列表/状态与到期、问题、资源及材料范围；详情为精确任务版本/回执 | A：tasks、task；保留本人授权；DAG 仅在依赖数据存在时；无真实写入口不提供执行/取消 |
| Operations | 页面首部就绪数、最老就绪时长、待验数（真实数据）；水位/滞后、开放缺口、停止原因；下方诊断时间线或表 | A：operations、diagnostics；角色拒绝、UNKNOWN 仅展示服务返回内容；非全局实时监控 |
| Budget | 账户表/选中账户详情：unit_ref、limit、spent、held、unknown_held、window_ref、scope_ref、account_ref、snapshot | A：budget；20+4 原游标同快照等验收用例，9007199254740993 等大整数原样；按单位分组不跨单位加总 |
| Publication governance | 分步核对公开投影→独立审查→批准发布；主列显示判断版本、内容摘要、依据与表单，侧列精确摘要/审查引用/回执 | A：preview/review/publish；保留理由、确认、命令 ID、安全重试、人工与独立性拒绝；发布批准不自动公网部署 |
| Knowledge | 研究记录、历史失败与来源列表、详情、明确检索范围 | B：用 record/现有合法读信息；无完整检索服务则不提供虚假搜索 |
| Decisions | 决策时间线、选中/暂缓原因、策略版本、候选与许可/预算依据 | B：当前授权记录可呈现已实际提供字段；完整候选/人为干预写能力另按服务批准 |
| Projects / Goals | 研究目标、版本、观察窗、允许范围、项目列表（仅授权） | B：当前 entry/可授权记录优先；创建与修订沿现有管理入口 |
| Methods & Strategies | 方法/协议列表、版本详情、试验/批准/撤销状态；策略详情、实际对照与激活记录 | B：实际可读信息；无已批准 Web 入口的审批、激活不作本轮新增 |
| Participation / Network | 参与说明、本人授权信息、已分派任务、退出路径 | B：实际 ARP 及授权查询/退出能力；真实 Codex 需 C1/C2，其他平台后续 |
| Settings / Safety | 语言/主题/减少动效、退出；治理安全状态与受控入口 | B：偏好立即实现；急停、撤权、恢复必须复用真实 DEV-027 等已批准入口，不造演示操作 |

A 是已有 DEV-025 的 UI 视觉与交互改造，不重新实现领域层；B 是全站设计预留，可按真实现成能力逐步接入。没有新接口的 B 页面不进入本轮生产菜单。公开与私有查询在服务端严格分离。设计原型可以展示所有布局，但必须始终标注演示。

## 3. 核心页面布局图（逻辑布局，非固定像素）

```text
PUBLIC HOME
┌ Eureka ───── Explore Discoveries Research Network About ─ EN ◐ Participate ┐
│                                                                            │
│  AGI evidence exploration                    fine evolving curve           │
│  Large mission title                         (decorative, pausable)        │
│  One sentence + Explore ↗                                                  │
│                                                                            │
│  Private preview / publication state                           Pause motion │
├────────────────────────────────────────────────────────────────────────────┤
│  Selected findings (published only / honest empty state)                  │
│  editorial list → precise judgment version                                │
│  Research methods → participation → About → footer                        │
└────────────────────────────────────────────────────────────────────────────┘

EXPLORE (public or authorized; never mix data)
┌ scope + snapshot               Graph | Timeline | Table      filter/reset ┐
│ legend           selected research relationships           context detail │
│                  labeled directed edges and versions       close / sources│
│                  pan / zoom / keyboard navigation                         │
│ data time / current page / historical snapshot (if available)             │
└────────────────────────────────────────────────────────────────────────────┘

EDITORIAL DETAIL                           STUDIO
┌ global nav ──────────────┐               ┌ brand / project / identity / exit ┐
│ breadcrumb / state       │               │ Research | Tasks | Operations | ...│
│ title + precise version  │               │ heading / snapshot / local tabs   │
│ summary / scope          │               │ data list / graph   | selected     │
│ evidence and alternatives│               │ (or exact table)    | record detail│
│ sources / version history│               │ pagination / equivalent table      │
└─────────────────────────┘               └────────────────────────────────────┘
```

列表、图谱、详情必须互相可达；无权限时显示安全拒绝或无授权记录；深链接只在服务允许公开标识时可用。页面恢复按合法会话和当前权限重新查询，不将先前缓存误当当前权限。

## 4. 关键流程

1. 公众：Home → Explore → 已发布判断（或无可披露记录）→ 来源/版本→ Methods/Participate。公共接口未上线时允许静态使命与方法页，其他内容显示“当前预览未接入公开研究数据”，不调用私有宿主。
2. 授权：Studio entry → 服务端合法 landing → timeline/evidence/coverage → 点击版本或输入已授权记录引用 → record → 返回同范围列表；刷新到最新与继续原游标是两个操作。
3. 参与者：entry → My tasks → task detail → 查看实际授权范围和提交/退出说明；真实动作继续经 ARP 与现有批准入口；过期/撤销清理会话和私有数据。
4. 运营：operations → diagnostics → budget → account detail / equivalent table。显示投影水位和滞后，运营角色不自动获得其他项目或所有预算账户。
5. 发布：读取判断版本 → 服务器生成待审公开投影/摘要 → 独立审查主体核对并签署决定与理由 → 不同的具名人工批准者提交审查引用、同版本和同摘要 → 权威回执。版本冲突重新核对；未知结果保留原命令 ID 与相同输入重试或按合法方式对账；拒绝和撤回不显示成功。
6. 任何页面：主题/语言切换不改变权限、查询快照、已填合法表单或命令标识；仅在导航需要时取消/重新加载；不将敏感内容写入偏好存储。

## 5. 当前代码核查及衔接策略

核查时 main@9a53e94f 已合并 DEV-004～020 的内核/研究相关实现、DEV-021 离线、DEV-023 离线、DEV-024 和 DEV-026（按实际已合 PR 核对，不将合并等同负责人验收）；DEV-017 合成闭环已有记录。DEV-025 私有 Web 在 PR #31，候选 @11fdc6348，Contract validation、Engineering quality、Compose acceptance 均通过；DEV-027 PR #32 在核查时 Compose acceptance 失败，其他两个工作流通过。DEV-022 的真实参与和 DEV-028 首版集成尚未看到完成合并证据。

PR #31 实现 8 个视图、真实授权 entry、同源代理、分页、等价表、发布流程与既有夹具。**保留其已实现功能及验收原件**。本设计不要求 #31 重做、重启准入或停止其他开发；可按其功能评审正常合并，再在合入后的最新 main 基础上实施视觉改造，或由负责人选择与 #31 协作进行。不要从旧占位页面重新造一套 Web，不修改现有通过的历史验收报告。

## 6. Codex 实施次序（DEV-025 内的 UI 增量，不新增正式依赖）

| 工作切片 | 改动建议与交付 | 通过条件 |
| --- | --- | --- |
| UI-1 Foundation | 基于最新已合 DEV-025 代码，提取 token、共享 layout、i18n、主题、可访问导航/按钮/表格/状态组件；建立 public + studio 组合根 | 现有登录/8 视图/治理语义不退化；深浅与中英切换；所有原检查 |
| UI-2 Public shell | 私有宿主内实现 Home、Explore 公共外观、Discoveries、Research、Methods、Network、Participate、About；复用 Essence 原型视觉、静态/未开放状态 | 无私有 API 请求、假公开数字或生产开放；导航、返回、响应式、暂停/减少动效 |
| UI-3 Research Studio | 重构时间线、主张证据、覆盖、任务/记录详情，轻量图谱、精确等价表和局部导航 | 真实夹具逐页核对权限、分页、来源、版本、反例、撤回/缺失与错误；移动端等价入口 |
| UI-4 Operations & governance | 运行、诊断、预算及现有发布治理视觉；保留输入/确认/回执、冲突、未知结果；仅已获授权动作 | 原六类身份和独立性、过期/撤权、预算大整数/快照/分页、重试回执的真实浏览器回归 |
| UI-5 Integration | 对当前代码执行 format/lint/typecheck/test/build、私有夹具、对应集成测试；文档与实际页面截图 | 记录 PASS/FAIL/NOT RUN、变更/回退；不要求真实外部资源或公网来验收 UI |
| 后续公开接入 | DEV-031 对应获准的发布只读投影、可见性/撤回、安全与真实参与；方法/策略/知识/急停扩展按对应服务能力 | 独立审批、权限/数据披露/缓存/撤回测试，不阻塞现有私有 UI |

UI-2 与 UI-3 可按组件约定并行；UI-4 不需要等待公共页面全部完成。与 DEV-027 仅在真实新增安全写操作时存在依赖，不增加现有核心 DAG 的前置边。组件/路径/视觉细节属于 DEFAULT，可根据当前代码与浏览器实测直接调整。HARD 保留全部原约束；没有服务的未来功能 DEFER。若 #31 尚未合并，先做独立设计/样式预备或以其当前授权分支协作，不把两套业务实现合并。

## 7. 验收与交付

| 验收维度 | 检查 |
| --- | --- |
| 全站一致性 | 公共和 Studio 所有实际实现页面统一 Essence token/字体/导航/分隔线；无传统后台首页、装饰粒子或大面积彩色渐变 |
| 路径与可用性 | 每条实际可用入口有明确目标，深浅、中英、320/390/768/1280/1440px 等代表宽度，键盘、缩放、焦点、对比、暂停/减少动效；未实现功能不提供假按钮 |
| 真实数据 | 复用现有 tools/serve_web_fixture.py research / governance 在隔离真实 PostgreSQL/S3 与生产构建中测试；等价表与当前授权响应一致；记录真实快照及水位 |
| 权限与错误 | 参照 PR #31 的 participant、operator、scoped-operator、reviewer、service、approver；测试跨项目/受限引用、过期/撤权/退出、过时响应与无权限聚合；不降低原断言 |
| 科学真实性 | 版本、来源链、分母、不可比、反证、判断/任务/发布分离；撤回与公开限制；无模拟数据冒充真实，无 AGI 已证明声明 |
| 治理与预算 | 保持原命令 ID、原输入重试与独立性；大整数原样，UNKNOWN 子集，逐单位/窗口/账户与同快照翻页 |
| 自动检查 | apps/web 的 npm run format:check、lint、typecheck、test、build；适用后端/Compose/CI 与现行 TC-11/12/32、MVP-X05。对未改后端的样式增量使用风险相称回归，不引入额外全局开发门禁 |
| 证据与回退 | 桌面/移动实际截图、实际测试命令和结果、未接入项及安全回退。回退仅前端与路由，权威研究/治理历史不回滚；未公开时停用公开路由数据接入 |

上述 UI-1～5 是 PR #33 设计时的实施计划。当前核查 main@024a082b，PR #31 已将 Essence 私有首版合入正式工程，主要实现及隔离浏览器证据见 [DEV-025 Essence](../验收/DEV-025-Essence工作台.md)。第 5 节为历史设计基线，不是当前 PR 状态。后续不重复整体视觉改造，依 [26 第 4 节](26-系统运行集成与持续科研设计.md#4-web-产品增量设计m3)、[27 M3](27-后续开发任务与集成验收计划.md) 连接正常持久项目宿主，补首版 FR-12 所需实际路径和按需 B 类增强；公开投影另属 DEV-031。未获批准的接口、真实费用与开放不自动启用，其他工作不受阻。
