import { WorkspaceError } from "./messages";
export const screens = {
  goals: "研究目标",
  research_foundation: "科研基础",
  timeline: "科研时间线",
  events: "科研事件",
  decisions: "科研决策",
  decision_rounds: "决策轮次",
  evidence: "主张与证据",
  knowledge: "科研知识",
  coverage: "观测覆盖",
  tasks: "我的任务",
  diagnostics: "任务与许可",
  operations: "运行看板",
  budget: "预算账户",
  executors: "执行器资源",
  governance: "发布治理",
  methods: "协议、方法与策略",
} as const;
export type Screen = keyof typeof screens;
export type Row = Record<string, unknown>;
export function isRow(value: unknown): value is Row {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
export async function query(
  access: string,
  view: string,
  input: Row = {},
  signal?: AbortSignal,
): Promise<Row> {
  const res = await fetch("/workspace", {
    method: "POST",
    cache: "no-store",
    signal,
    headers: {
      "Content-Type": "application/json",
      Authorization: "Bearer " + access,
    },
    body: JSON.stringify({ view, ...input }),
  });
  const value: unknown = await res.json();
  if (!isRow(value)) throw new WorkspaceError("INVALID_RESPONSE");
  if (!res.ok) {
    const code = String(value.code ?? res.status);
    throw new WorkspaceError(
      code,
      typeof value.correlation_id === "string" ? value.correlation_id : "",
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
  occurred_at: "发生时间",
  event_type: "事件类型",
  event_ref: "事件引用",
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
  claim_ref: "主张编号",
  revision_ref: "知识修订编号",
  first_observed_at: "首次观测时间",
  source_versions: "来源版本",
  intent_ref: "意图引用",
  proposal_ref: "提案引用",
  proposal_reason: "提案依据",
  compilation_status: "编译状态",
  task_state: "任务状态",
  decision_ref: "决策引用",
  strategy_version: "策略修订",
  strategy_ref: "策略版本引用",
  outcome: "决策结果",
  estimated_cost: "预计成本",
  cost_unit: "成本单位",
  basis_ref: "触发观测引用",
  ranker: "排序规则",
  lane: "决策队列",
  score: "得分",
  score_parts: "评分分项",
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
      throw new WorkspaceError("INVALID_RESPONSE");
    return [result];
  }
  const rows = result[screen === "budget" ? "accounts" : "items"];
  if (!Array.isArray(rows) || !rows.every(isRow))
    throw new WorkspaceError("INVALID_RESPONSE");
  return rows;
}
