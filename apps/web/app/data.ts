export const screens = {
  timeline: "科研时间线",
  evidence: "主张与证据",
  coverage: "观测覆盖",
  tasks: "我的任务",
  diagnostics: "任务与许可",
  operations: "运行看板",
  budget: "预算账户",
  governance: "发布治理",
} as const;
export type Screen = keyof typeof screens;
export type Row = Record<string, unknown>;
export function isRow(value: unknown): value is Row {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
const errors: Record<string, string> = {
  WORKSPACE_OFFLINE: "私有项目宿主尚未连接。",
  UNAVAILABLE: "服务暂时不可用，请重试。",
  INVALID_CREDENTIAL: "凭据无效或当前身份不能使用该入口。",
  SCOPE_DENIED: "当前身份没有此项权限。",
  REVOKED: "授权已撤销或过期。",
  NOT_FOUND: "记录不可见或不存在。",
  VERSION_CONFLICT: "版本或快照已变更，请重新查询。",
  INDEPENDENCE_UNMET: "独立性条件未满足。",
  BAD_REQUEST: "请求无效，请检查引用或重新查询。",
};
export async function query(
  access: string,
  view: string,
  input: Row = {},
): Promise<Row> {
  const res = await fetch("/workspace", {
    method: "POST",
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      Authorization: "Bearer " + access,
    },
    body: JSON.stringify({ view, ...input }),
  });
  const value: unknown = await res.json();
  if (!isRow(value)) throw Error("服务返回了无效的数据。");
  if (!res.ok) {
    const code = String(value.code ?? res.status);
    throw Error(
      [errors[code], code, value.correlation_id].filter(Boolean).join(" · "),
    );
  }
  return value;
}
export const labels: Record<string, string> = {
  version_ref: "版本引用",
  entity_ref: "实体引用",
  kind: "类别",
  version: "版本",
  recorded_at: "记录时间",
  summary: "摘要",
  state: "状态",
  assessment: "判断",
  alternative: "替代解释",
  disposition: "处置",
  next_question: "后续问题",
  reason: "原因",
  independent_units: "独立单位数",
  unit_definition_ref: "单位定义",
  cost_units: "成本单位数",
  source_ref: "来源版本",
  target_ref: "目标版本",
  item_type: "关系类别",
  configuration_ref: "配置",
  protocol_ref: "协议",
  scorer_ref: "评分器",
  window_ref: "窗口",
  effective_denominator: "有效分母",
  planned_denominator: "计划分母",
  incomparable_count: "不可比数",
  publication_state: "发布状态",
  retracted_at: "撤回时间",
  status: "覆盖状态",
  subject_config: "对象配置",
  subject_version: "对象版本",
  window_key: "观测窗口",
  observations: "观测数",
  task_family: "任务族",
  due_at: "到期时间",
  goal_id: "目标",
  task_ref: "任务引用",
  ref: "记录引用",
  detail: "明细",
  ready_count: "就绪任务",
  oldest_ready_seconds: "最老就绪时长（秒）",
  pending_validation_count: "等待验证",
  open_gap_refs: "开放缺口",
  stop_reasons: "停止原因",
  projection_ref: "事件水位",
  account_ref: "账户",
  scope_ref: "范围",
  unit_ref: "单位",
  limit: "额度",
  spent: "已花",
  held: "占用",
  unknown_held: "其中 UNKNOWN",
  project_id: "项目",
  as_of: "数据时间",
  snapshot_ref: "快照",
  task_id: "任务",
  question: "研究问题",
  row_version: "任务版本",
  judgment_ref: "判断版本",
  public_projection_ref: "公开投影摘要",
  review_ref: "审查引用",
  publication_ref: "发布引用",
  reviewer_ref: "审查主体",
  content: "公开内容",
  record: "审查记录",
  recorded: "记录",
  decision: "决定",
  published_at: "发布时间",
  authorized_content: "授权内容",
  source_refs: "来源引用",
};
export function display(value: unknown): string {
  if (value === null || value === undefined) return "未提供";
  if (Array.isArray(value) && value.length === 0) return "无";
  if (typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}
export function rowsFor(screen: Screen, result: Row): Row[] {
  if (screen === "operations") {
    if (
      typeof result.projection_ref !== "string" ||
      ![
        "ready_count",
        "oldest_ready_seconds",
        "pending_validation_count",
      ].every(
        (k) =>
          typeof result[k] === "number" ||
          (typeof result[k] === "string" && /^\d+$/.test(result[k])),
      )
    )
      throw Error("运行投影不完整。");
    return [result];
  }
  const rows = result[screen === "budget" ? "accounts" : "items"];
  if (!Array.isArray(rows) || !rows.every(isRow))
    throw Error("查询返回的数据表不完整。");
  return rows;
}
