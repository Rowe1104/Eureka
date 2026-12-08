# Eureka Web 2.0 — Essence 总体架构与功能设计

> Item 138 更新了人类研究读面：主站提供免登录项目、列表、详情、研究直播与 Agent 状态，旧 Studio 路由重定向。下文保留 Essence 设计与旧 Studio 基线；现行入口、展示字段、数据保护及写入权限见 [Observatory 展示契约](contracts/observatory-display.md)。

> 现行硬约束继续有效；原初始状态、历史开工顺序和示例不代表当前待开发任务。当前能力见 [01](../01-当前能力.md)，后续唯一活动计划见 [WP-00～06](../03-无人值守开发计划.md)；当前仅待负责人授权 WP-00，WP-00 全部适用验收完成并经负责人确认后，才可另行授权 WP-01，科研扩展见 [02](../02-无人值守科研架构.md)。 私有 Studio 优先支持每包实际后端数据、候选版本及科研状态预览；公开 Observatory 继续暂缓。

| 属性 | 内容 |
| --- | --- |
| 设计版本 | Web Essence 1.0，基于已确认的极简视觉方向 |
| 核查基线 | main@9a53e94f69a9a4131721eaf2bc57dfdc81bdf60e；DEV-025 候选 PR #31 @11fdc6348ef6a201f358ae654788da102323c87b |
| 范围 | 全站信息架构、公共体验、授权科研空间、参与与治理、前端与权威服务边界 |
| 实施 | 复用现有 Next.js / React / TypeScript 与 DEV-024/025/026；不重写 DARE 或业务接口，不新增正式 DEV 编号 |
| 配套 | [视觉与交互规范](24-Web视觉与交互规范.md)、[页面设计与实施交接](https://github.com/Rowe1104/Eureka/blob/df96741a7373188a4db389fa5cc6b0cb24c85024/docs/%E5%BC%80%E5%8F%91%E5%9F%BA%E7%BA%BF/25-Web%E9%A1%B5%E9%9D%A2%E8%AE%BE%E8%AE%A1%E4%B8%8E%E5%AE%9E%E6%96%BD%E4%BA%A4%E6%8E%A5.md)、[原型目录](https://github.com/Rowe1104/Eureka/blob/df96741a7373188a4db389fa5cc6b0cb24c85024/docs/%E5%BC%80%E5%8F%91%E5%9F%BA%E7%BA%BF/web-essence/README.md) |

## 1. 产品定位与原则

Eureka 是开放式 AGI 实证线索与潜在机制探索平台，而非企业管理后台、模型训练平台或 AGI 能力排行榜。访客第一眼理解研究使命，并可逐步深入问题、假设、实验、证据、反例和精确版本。科研人员在授权空间继续同一套信息语言，管理控制服务科研而不占据公共站点。不要用 AGI 达成百分比、未经证实的发现数量、假在线节点或虚构实时流量营造进展。

**开放形态与开放部署是两个维度。** 此次确定开放平台的最终信息架构与视觉目标；D-05、G0-C、G0-D、DEV-031 仍然有效。首期本地或私有预览，不修改仓库/服务可见性，不开放真实数据、用户自注册或真实资源。公共外观可以先开发，实际公开数据/参与必须另行授权。公开内容仅从独立审查、发布、脱敏、撤回处理后的公开投影取得，不能通过私有读取接口拼装。

## 2. 两类空间，一个品牌

| 空间 | 主要人群 | 产品任务 | 布局 |
| --- | --- | --- | --- |
| 公共 Observatory | 普通访客、研究者、潜在贡献者 | 理解使命 → 观察研究 → 查证依据 → 了解参与 | 顶部文字导航、编辑式内容、全幅探索画布、页脚；无常驻后台侧栏 |
| 授权 Studio | participant、operator、reviewer、approver、负责人等已登记主体 | 查阅自己被授权的研究、任务、运行、预算及治理记录 | 同一品牌顶栏 + 局部上下文导航；列表、详情、图谱与必要表格；高风险操作独立流程 |

身份/权限不是视觉角色；各能力、对象、边、字段与动作均以服务端判定为准，角色名称不能替代授权。一个人可能具备多种能力；审查与发布独立性由服务端强制，不因切换标签而改变。登录后进入服务端返回的合法 landing。无权限项目、节点、总数、搜索提示及关联不得因导航、预加载、缓存或错误文案泄露。

## 3. 信息架构及页面范围

以下路由为推荐前端信息架构（DEFAULT，可按实际 Next 路由组织等价调整）；不是新增 OpenAPI 路由。现有 POST /workspace 是私有同源代理，不能直接与同路径页面冲突，保留该入口；Studio 建议使用 /studio。公开站点首期受私有宿主访问边界保护。旧根路径登录迁移到 Studio 时保留明确可达入口和必要兼容，不影响既有测试/使用。

| 公众导航 / 页面 | 推荐路径 | 主要信息与交互 | 当前实现边界 |
| --- | --- | --- | --- |
| Home | / | 使命、克制曲线、Explore 主入口、精选已发布研究、方法概述、参与说明 | 首期可静态介绍；无获准数据时显示真实空状态 |
| Explore | /explore | 可平移/缩放的研究关系图，研究范围、图例、选中详情、时间线/等价表 | 复用图谱组件；公开数据尚未授权，不调用私有 API |
| Discoveries | /discoveries | 按公开判断版本排列的研究发现/挑战/不确定，筛选与时间 | 首期静态空状态；真实公开投影待批准 |
| Discovery detail | /discoveries/[publicId] | 判断及版本、限定适用范围、方法、分母/独立单位、反例、来源与更正 | 仅批准披露字段；撤回可留依法获准的撤回提示，不显示已撤回内容 |
| Research | /research | 研究方向、问题、方法和当前可披露进展 | 不将内部项目数量、分支或候选主张冒充公开成果 |
| Research detail | /research/[publicId] | 问题、已发布版本链、协议和可核查来源 | 仅公开范围；无证据时明确未形成判断 |
| Methods | /methods | 研究方法、证据与独立验证原则、获准协议版本 | 可先发布项目方法论介绍；不得披露隐藏种子/真值或私有方法 |
| Network | /network | 参与方式、执行器类型、获准的匿名聚合 | 首期介绍接入模式与授权状态，不显示假全球实时图或私有节点/用量 |
| Participate | /participate | 加入说明、权限/数据/时长/预算/退出、进入授权入口 | 首期仅说明和已存在的私有入口；真实接入按 DEV-021/022 与 C1/C2 |
| About | /about | 使命、科学严谨性、开放政策、免责声明、版本 | 不宣称 AGI 已实现；不得伪造机构/伙伴或发表成果 |
| Studio entry | /studio | 私有个人访问码、连接状态、身份/项目入口 | 复用 DEV-025 entry，不创建公共注册或密码系统 |

公共顶栏默认 Explore / Discoveries / Research / Network / About，右侧语言、主题、Participate 或 Studio。Methods 在 Research、About、页脚可达；不是隐藏页面。窄屏折叠菜单，所有页面可回首页。公共数据可使用公开稳定标识；私有引用默认留在当前会话状态，不把受限标识、凭据或材料写入 URL/历史、分析事件或公开索引。

| 授权工作区 | 推荐路径（或本地视图） | 首期数据入口/处置 |
| --- | --- | --- |
| Project / Overview | /studio | entry + 当前项目与合法 landing；项目创建、切换仅在已授权能力存在时提供 |
| Research / Timeline | /studio/research | timeline；按版本/时间、替代解释、处置、后续问题，点击 record |
| Explore / Evidence | /studio/explore | evidence + record；可访问端点、版本边、关系标签、撤回、来源链；列表/图谱切换 |
| Coverage | /studio/coverage | coverage；目标×配置×版本×任务族×窗口；观测数与缺口 |
| My tasks | /studio/tasks | tasks + task；本人任务、资源/材料范围、状态及回执，禁止补造认领/执行按钮 |
| Operations / Diagnostics | /studio/operations | operations + diagnostics；许可、队列、待验、UNKNOWN、停止原因、投影水位、任务诊断 |
| Resources / Budget | /studio/resources | budget；按账户/单位/范围/窗口；保留精确整数、预留和 UNKNOWN 子集 |
| Publication / Governance | /studio/governance | preview → review → publish；明确判断版本、摘要、独立审查、命令 ID、理由及回执 |
| Knowledge | /studio/knowledge | 优先使用已有授权记录/来源链；通用检索、失败经验聚合若无已批准读入口则延期 |
| Decisions | /studio/decisions | 当前时间线/记录中已获准的决策信息；完整候选排序、策略版本和新干预入口按实际服务能力扩展 |
| Projects / Goals | /studio/projects | 当前项目与已授权目标信息；创建、目标变更继续用既有管理入口直至对应 Web 契约批准 |
| Methods & Strategies | /studio/methods | 当前可见协议和方法版本；DEV-019/020/026 已有管理命令不自动成为浏览器写接口 |
| Agent / Participation | /studio/participation | 本人任务、授权范围、退出说明；节点管理、授权/撤销界面需真实受控接口 |
| Settings / Safety | /studio/settings | 语言主题、会话退出；急停、恢复、撤销等只在 DEV-027 等真实受控入口及授权可用后接入 |

前八类核心研究/运营/治理视图是 DEV-025 已有功能的视觉重构范围，保留所有实际读取、分页、详细信息和等价表。其他工作区是完整产品目标，不等同本轮新增业务需求：有接口即可复用，没有接口则不生成假按钮或未实现的管理面。页面可在设计原型中以明示“设计预览/尚未接入”的方式展示，不进入生产菜单承诺。

## 4. 前端结构与数据边界

建议以共享 design tokens、公共与授权 layout、基础可访问组件、领域视图及 API 适配分层。组件库、CSS Modules/普通 CSS、图谱实现可由 Codex 按现有项目选择；优先原生 SVG/DOM 与 CSS，数据量增大才评估 Canvas/虚拟列表，不为装饰引入重型引擎。公共静态内容可 SSR/静态渲染，交互画布按需加载；私有数据不在公共 bundle、SSR 静态输出或服务端缓存中注入。客户端仅负责投影展示、交互状态与输入校验，服务端仍是权威。

```text
Public layout ─ static mission / approved public projection (future)
             └─ shared editorial components + Explorer
Studio layout ─ authenticated entry (existing)
              └─ feature views / selectors / exact equivalent table
                  └─ existing same-origin POST /workspace
                      └─ private project host
                          ├─ ResearchReads
                          ├─ OfflineARP / OfflineEvidence
                          └─ Governance
                              └─ DARE authoritative state
```

基于现有 apps/web/app/data.ts、workbench.tsx、views.tsx、governance.tsx、workspace/route.ts 渐进拆分。保留 same-origin 校验、内存访问码、no-store、私有宿主配置、请求大小/超时/重定向约束、服务端权限、项目隔离、游标快照及治理回执。不将访问码/ARP/staff bearer 存在 localStorage、sessionStorage、Cookie、URL、普通日志或公共客户端构建中。主题/语言/无障碍偏好可本地保存（仅非敏感偏好）。登录、退出、页面隐藏和撤权时按现有会话边界清除相关状态；异步响应按主体/项目/视图/快照隔离，退出或切换后不得重新显示旧数据。

实际私有查询以当前服务返回字段为准：timeline/evidence/coverage/diagnostics/operations/budget/tasks/task/record/entry；治理 preview/review/publish。未知字段安全呈现为授权记录，未知状态不猜测；真实新公开读接口及治理写接口遵循 04 和机读契约审批，不由 UI 草图自行发明。具体布局和映射见 25。

## 5. 科研语义与状态

- 科研判断支持/挑战/不确定与任务 READY/RUNNING/终态、发布/撤回是独立维度；不以任务成功自动升级证据。
- 科研图只画本次授权响应中的节点和有向边，标注精确版本、关系类型与范围。分页画布显示“本页/当前快照”，不能暗示全图；跨页加载须经原授权接口且保持同一快照。
- 时间轴有真实记录时间或已选快照才可回溯；当前读接口不提供的历史快照功能标为未来能力。不能通过模拟动画伪造实时事件、未来判断、隐藏来源或完整性。
- 先授权再聚合；观测配置、协议、评分器、窗口、单位、分母不可比时不作趋势比较。没有授权行、无记录、未提供、不公开、UNKNOWN、零值各自表达。未提供字段不得反推受限记录存在。
- 每一视图明确数据时间、快照/投影水位、实际范围、异常、退回路径。预算按单位分列，UNKNOWN 是 held 子集，不重复加总；精确大整数不经 JS Number 损失。
- 正式审查/发布只使用服务器认可的版本、公开摘要、独立审查及人工身份；未明确成功时显示待核对，以原命令 ID 与原内容安全重试或回执查询，不能自动生成新命令重复提交。所有危险操作保留现有确认与审计。

## 6. 约束优先级

HARD：科学真实性、身份/权限、发布/撤回、审计、资源、状态机、版本语义、实际测试与既有安全门禁，按 00/04/13/14/16/18/21。DEFAULT：本文件的信息架构、路径、组件、视觉 token、间距、动效速度与布局等可逆细节，遵循 Essence 基准并按实际验证调整；不要求逐像素复制原型。DEFER：未来真实开放、复杂 WebGL、全网实时图、通用搜索、未开放的管理操作及大规模渲染，由对应任务与批准决定，不阻塞当前私有 Web 或其他开发。
