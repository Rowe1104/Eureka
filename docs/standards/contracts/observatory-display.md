# Observatory 展示契约

Item 138 定义主站的匿名可见范围。私有开发宿主绑定一个项目，主站展示该宿主原有的人类研究读面。部署仍遵循现有宿主及网络边界。发布、成果审查与独立盲评保留原有业务状态、批准与写权限。

## 接口

浏览器及无凭据客户端使用 `GET /display`。Next.js 同源代理仅向私有宿主的固定展示路径转发查询，不转发认证、Cookie 或其他调用方头部。宿主使用项目绑定和只读 PostgreSQL 一致性快照。响应 `Cache-Control: no-store`。该接口是 Web 展示契约，与 ARP 1.0 客户端契约并行。

| 查询字段 | 类型及含义 |
| --- | --- |
| `view` | 下表的读面键，也可用默认 `live` |
| `ref` | 可选 UUID，在指定读面投影中筛选精确记录 |
| `goal` | 可选 UUID，仅返回绑定确切目标的展示记录 |
| `pin` | `live` 读面持有焦点的确切记录 UUID，仍按原目标与可见性条件筛选 |
| `claim` / `source` | 知识读面可按精确主张或可见来源版本筛选，两个条件同时给出时取交集 |
| `offset` | 可选非负整数，上限 100000。每页 24 行，按时间降序和稳定引用排序；含 `ref` 时省略 |

重复、未知或非法参数返回 400。不存在的详情返回 404。依赖不可用返回 503。接口只提供 GET，匿名调用原有 `POST /workspace` 与 ARP 特权命令仍被拒绝。

```json
{
  "project_ref": "9b4f96a4-05c1-444e-8898-a62727ad0355",
  "project_state": "open",
  "as_of": "2026-12-08T06:15:00Z",
  "next_offset": null,
  "items": [
    {
      "ref": "b01c6910-9712-42b6-952f-d2dc392a47f0",
      "kind": "Task.Started",
      "state": "working",
      "at": "2026-12-08T06:14:52Z",
      "revision": "3",
      "goal_ref": null,
      "related_ref": "c125f5af-5cac-4286-93cd-2c2d8de344f9",
      "related_view": "tasks",
      "result": null,
      "details": {},
      "links": []
    }
  ],
  "agents": {
    "registered": 0,
    "online": 0,
    "working": 1,
    "expired": 0,
    "disconnected": 0
  }
}
```

时间采用 RFC 3339；可空时间表示源记录无时间字段。版本序号使用十进制字符串保留精度。引用使用原研究对象的稳定 UUID，保留版本与回执的对应关系。项目详情使用项目引用，研究基础详情使用 `research_version.version_ref`，回执详情使用 `research_append.receipt_ref` 并关联冻结清单 `version_ref`。分页实时重读，数据变化时使用具体引用对账。

## 首页研究过程图

`GET /display?view=live` 附带 `process`。它包含当前 `goal_ref`、可选择的 `goals`、`nodes`、`edges`、最近可见记录的 `latest_key` 与 `truncated`。目标建立后可以只有目标节点，后续环节由已提交记录进入图。默认打开最近有记录的目标，打开期间保持该目标。一次快照最多 48 个记录节点和 12 个由版本内竞争解释形成的子节点。相同类型的记录按发生时间选取，决策轮优先显示最新八轮和焦点轮次，保留其他环节的节点空间。时间线保留后续回查。背景更新使用稳定键与焦点记录的 `pin` 保留选中节点；不可见记录仍由服务端移除。

首页先呈现当前或最近一条可追溯路径，包含问题、检验解释、实验、同一冻结版本的主试与复验，以及能追溯的随后决策，其余分支按需展开。随后决策需有实际记录的触发或任务意图绑定。当前等待处显示记录的状态或原因。缺少关联时保留未知提示。图节点复用同一目标、科研基础、关联结果、决策轮和任务读面的字段。历史研究轮次只使用已存的 `round_number`，决策轮次使用实际决策记录版本。版本内的竞争解释键由不可变假设版本和解释位置构成，打开详情仍定位原版本。任务位置只有在有效 ARP 授权、最近服务端活动、当前项目/全局代次及有效租约共同成立时才显示匿名工作中人数。不能确认的 Agent 归属留空。

| 边类型 | `evidence_ref` 及后端依据 |
| --- | --- |
| `goal_record` / `goal_intent` | 研究计划或意图的目标外键 |
| `version_link` / `previous_round` | 子研究版本中实际存储的 `links[]` 或版本化轮次前驱 |
| `competing_explanation` | 原假设版本的竞争解释字段 |
| `manifest_receipt` / `task_receipt` | 运行回执的父清单引用、实际交付 Run 与任务的连接 |
| `result_source` / `validated_output` | 成果引用的回执产物，或在实际 Run 的验证事件中登记的产物 |
| `round_candidate` / `compiled_task` / `decision_permit` | 决策轮冻结候选、任务编译绑定及实际许可所指的决策记录 |
| `workflow_dependency` | 冻结工作流中存储的任务前驱 |
| `event_cause` | 事件存储中两个可见记录所对应的 `domain_event.causation_id`，表示流程触发关系 |

关系边具有稳定起终点、类型及来源引用。除 `event_cause` 均用虚线表示引用或记录绑定，触发边用实线表示；统计或科学因果结论通过原判断和证据解释。移动端在节点下同时呈现关系文字。研究材料、盲评分配、凭据及不可见端点仍由统一投影保护。

## 可见读面与兼容路由

旧 `/studio` 进入 `/research` 导航。旧查询 `ref`、`goal` 在有效 UUID 范围内保留。原 `/studio#<视图>` 选项卡深链由主站兼容，独立路径及详情跳转到对应主站页。无需输入访问码。

| Studio 读面或入口 | 新主站路径 | 展示数据 |
| --- | --- | --- |
| 项目入口 | `/research/projects[/<project>]` | 宿主绑定项目及其状态 |
| goals | `/research/goals[/<ref>]` | 研究问题、创建时间、目标与科研版本的链接 |
| research_foundation | `/research/foundation[/<ref>]` | 研究问题、机制、竞争解释与预测、上下文摘要、审查理由、冻结版本、成果摘要与撤回状态 |
| 版本内运行回执 | `/research/receipts[/<ref>]` | 原回执标识、序号、时间、结果、实际用量、可见合成汇总及冻结版本/目标交叉链接 |
| timeline | `/research/timeline[/<ref>]` | 研究版本、证据版本、回执及发布状态的顺序 |
| events | `/research/events[/<ref>]` | 已提交任务事件和可见的假设、知识、验证与分析里程碑，带发生时间与原记录链接 |
| decisions | `/research/decisions[/<ref>]` | 研究问题、提案依据、编译/等待状态、决策原因、评分、预计费用、目标/任务/决策轮与策略 |
| decision_rounds | `/research/rounds[/<ref>]` | 候选问题、选中/等待原因、排序依据与原策略版本 |
| evidence | `/research/evidence[/<ref>]` | 可显示的证据记录类型、文本摘要、主张状态、预测与反驳条件 |
| coverage | `/research/coverage[/<ref>]` | 观测配置、版本、任务族、观测窗、可见观测数与目标引用 |
| knowledge | `/research/knowledge[/<ref>]` | 原摘要、范围、主张及可见来源、首次观测、精确历史版本与撤回状态 |
| tasks | `/research/tasks[/<ref>]` | 研究问题、任务族、当前流程状态与事件历史 |
| operations | `/research/operations` | 可展示任务的等待、待验证、失败数 |
| diagnostics | `/research/diagnostics[/<ref>]` | 等待、认领、执行、提交、验证、重试、失败历史 |
| budget | `/research/budget[/<ref>]` | 可见预算账户、单位、时间窗、额度、可用余额、已花费、占用及其中 UNKNOWN |
| executors | `/research/executors` | 已注册接入方的匿名状态汇总及配置概况，分别显示执行器配置和已启用配置的数量 |
| governance | `/research/publications[/<ref>]` | 待审、审查、拒绝、发布、替换、撤回；有效已发布判断的结论枚举 |
| methods | `/research/methods[/<ref>]` | 研究协议、盲评协议、配置方法、方法候选、策略及安全状态 |
| 接入状态 | `/research/agents` | 与首页相同的 Agent 汇总 |

## 字段级迁移

| 旧读面的有意义字段 | 展示字段及限制 |
| --- | --- |
| `goals.question`、科研基础目标 `title` | `details.question` 来自 `research_goal.question`。涉及保护来源的目标保留导航和时间 |
| `research_version.payload` | 各版本按类型取固定键。问题、摘要、范围、竞争解释、计划判据和方法版本可见。代码、对象版本、种子、提示词、代次、账户、逐样本分配及测量正文保留在原路径 |
| `research_append` 的回执内容 | `ref/related_ref/revision/at` 对应 `receipt_ref/version_ref/sequence/recorded_at`，`goal_ref` 来自父版本。结果摘要、计量和无盲源的合成计数汇总可见。原始动作、提供商回执、账号、调用会话、材料摘要和错误正文受保护 |
| `knowledge.summary/scope/claim_ref/source_refs` | `details.summary/scope/claim_id` 及 `links` 中当前仍可见的确切版本。原修订 UUID 查历史；撤回后保留撤回状态并移除正文 |
| `budget.accounts` | `details.limit/available/spent/held/unknown_held` 为精确十进制字符串，`unit_ref/precision_digits/window_ref` 表示原单位。主体槽与可能揭示不可见运行用量的账户余额整体排除 |
| `decisions/decision_rounds` | `details.question/proposal_reason/reason/outcome/lane/score/estimated_cost` 等固定显示字段及冻结候选比较。运行票据、原始候选载荷和保护材料派生的轮次排除 |
| `governance` 审查与发布 | 可见状态与有效发布的结果枚举。审查权限、投票身份、签名及私有发布接口继续受原权限管理 |

例如账户额度 `9007199254740993`、已花 `7`、占用 `6`（含 UNKNOWN `2`）时，匿名列表和详情均可核对余额 `9007199254740980`。对同一知识修订显示其文案和范围；命中凭据形状的显示文案字段省略。源自保护材料的正文在查询阶段排除，文案筛选作为额外防线。

列表和详情共用同一投影。展示字段从源表显式提取。研究人员输入、原始执行正文、材料、链接签名、授权/账号、日志、请求和会话凭据、盲评分配、可关联样本分数及真值等均留在原受保护路径。投影排除隐藏材料及其衍生记录、盲评任务及其运行载荷；显示封存及发布状态。公开结果列只包含可见的固定枚举。独立留出集、评分键和盲评正文不进入前端响应、缓存、验证截图或诊断工件。

提案及其派生记录按提案存档的来源版本和触发工件重新核对。投影沿提案、意图、任务、Run、工件及研究版本的来源关系传播保护范围。冻结决策轮另检查各候选在当轮使用的观测和覆盖来源，以免受保护证据从摘要、轮次结果、排序理由或图节点再次出现。

## Agent 与页面连通性

| 状态 | 服务端证据 |
| --- | --- |
| 已注册 | 有已完成的 ARP 注册，授权有效，尚无后续被接受的请求 |
| 在线 | 授权有效，过去 30 秒内有被接受的 ARP 请求，当前无符合条件的有效任务租约 |
| 工作中 | 在线，当前持有同代次、未关闭、未到期的可展示任务租约 |
| 已过期 | 有效授权下最后活动已超过 30 秒且不足 90 秒，或授权已到期 |
| 已断线 | 最后活动至少 90 秒无更新，或当前授权已撤销或因项目/全局门失效 |

以 PostgreSQL 时间判定，多个注册凭证按 Agent 去重，以当前最有效的状态汇总；API 不返回客户端名称、主体、授权或会话标识。活跃 ARP 列表、认领、心跳等请求由服务端认证并成功处理后才记录。浏览器约每 4 秒请求最新快照，断线时清除旧状态并重试。该延迟和上述活动窗共同决定页面能观察到的状态。
