# Observatory 展示契约

Item 138 定义主站的匿名可见范围。私有开发宿主绑定一个项目，主站展示该宿主原有的人类研究读面。部署仍遵循现有宿主及网络边界。发布、成果审查与独立盲评保留原有业务状态、批准与写权限。

## 接口

浏览器及无凭据客户端使用 `GET /display`。Next.js 同源代理仅向私有宿主的固定展示路径转发查询，不转发认证、Cookie 或其他调用方头部。宿主使用项目绑定和只读 PostgreSQL 一致性快照。响应 `Cache-Control: no-store`。该接口是 Web 展示契约，与 ARP 1.0 客户端契约并行。

| 查询字段 | 类型及含义 |
| --- | --- |
| `view` | 下表的读面键，也可用默认 `live` |
| `ref` | 可选 UUID，在指定读面投影中筛选精确记录 |
| `goal` | 可选 UUID，仅返回绑定确切目标的展示记录 |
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
      "result": null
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

## 可见读面与兼容路由

旧 `/studio` 进入 `/research` 导航。旧查询 `ref`、`goal` 在有效 UUID 范围内保留。原 `/studio#<视图>` 选项卡深链由主站兼容，独立路径及详情跳转到对应主站页。无需输入访问码。

| Studio 读面或入口 | 新主站路径 | 展示数据 |
| --- | --- | --- |
| 项目入口 | `/research/projects[/<project>]` | 宿主绑定项目及其状态 |
| goals | `/research/goals[/<ref>]` | 目标存在、创建时间、目标与科研版本的链接 |
| research_foundation | `/research/foundation[/<ref>]` | 研究版本、阶段、审查、撤回状态以及目标引用 |
| 版本内运行回执 | `/research/receipts[/<ref>]` | 原回执标识、序号、时间、执行故障状态及冻结版本交叉链接 |
| timeline | `/research/timeline[/<ref>]` | 研究版本、证据版本、回执及发布状态的顺序 |
| events | `/research/events[/<ref>]` | 已提交任务事件、发生时间与任务链接 |
| decisions | `/research/decisions[/<ref>]` | 意图时间、编译或等待状态与目标引用 |
| decision_rounds | `/research/rounds[/<ref>]` | 决策轮次、时间、选中或等待状态 |
| evidence | `/research/evidence[/<ref>]` | 可显示的证据记录类型与版本状态 |
| coverage | `/research/coverage[/<ref>]` | 观测窗存续事件与目标引用 |
| knowledge | `/research/knowledge[/<ref>]` | 知识版本与撤回状态 |
| tasks | `/research/tasks[/<ref>]` | 项目任务与当前流程状态 |
| operations | `/research/operations` | 可展示任务的等待、待验证、失败数 |
| diagnostics | `/research/diagnostics[/<ref>]` | 等待、认领、执行、提交、验证、重试、失败历史 |
| budget | `/research/budget` | 已配置账户数 |
| executors | `/research/executors` | 已注册接入方的匿名状态汇总 |
| governance | `/research/publications[/<ref>]` | 待审、审查、拒绝、发布、替换、撤回；有效已发布判断的结论枚举 |
| methods | `/research/methods[/<ref>]` | 研究协议、盲评协议、配置方法、方法候选、策略及安全状态 |
| 接入状态 | `/research/agents` | 与首页相同的 Agent 汇总 |

列表和详情共用同一投影。展示字段从源表显式提取。研究人员输入、原始执行正文、材料、链接签名、授权/账号、日志、请求和会话凭据、盲评分配、可关联样本分数及真值等均留在原受保护路径。投影排除隐藏材料及其衍生记录、盲评任务及其运行载荷；显示封存及发布状态。公开结果列只包含可见的固定枚举。独立留出集、评分键和盲评正文不进入前端响应、缓存、验证截图或诊断工件。

## Agent 与页面连通性

| 状态 | 服务端证据 |
| --- | --- |
| 已注册 | 有已完成的 ARP 注册，授权有效，尚无后续被接受的请求 |
| 在线 | 授权有效，过去 30 秒内有被接受的 ARP 请求，当前无符合条件的有效任务租约 |
| 工作中 | 在线，当前持有同代次、未关闭、未到期的可展示任务租约 |
| 已过期 | 有效授权下最后活动已超过 30 秒且不足 90 秒，或授权已到期 |
| 已断线 | 最后活动至少 90 秒无更新，或当前授权已撤销或因项目/全局门失效 |

以 PostgreSQL 时间判定，多个注册凭证按 Agent 去重，以当前最有效的状态汇总；API 不返回客户端名称、主体、授权或会话标识。活跃 ARP 列表、认领、心跳等请求由服务端认证并成功处理后才记录。浏览器约每 4 秒请求最新快照，断线时清除旧状态并重试。该延迟和上述活动窗共同决定页面能观察到的状态。
