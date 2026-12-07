"use client";
import { useEssence } from "./essence";
import { labels, type Row } from "./data";

export function useFormat() {
  const { t, language } = useEssence();
  function field(k: string) {
    const en = k.replaceAll("_", " ");
    return language === "en"
      ? en.charAt(0).toUpperCase() + en.slice(1)
      : (labels[k] ?? extra[k] ?? k);
  }
  function value(v: unknown) {
    if (v === null || v === undefined) return t("Not provided", "未提供");
    if (Array.isArray(v) && !v.length) return t("None", "无");
    return typeof v === "object" ? JSON.stringify(v, null, 2) : String(v);
  }
  return { field, value, t };
}
const extra: Record<string, string> = {
  sha256: "SHA-256",
  retraction_reason: "撤回原因",
  analysis_ref: "分析引用",
  reopen_conditions: "重新审查条件",
  conditions_ref: "条件引用",
  missing_conditions: "缺失条件",
  first_seen_at: "首次观察时间",
  discriminator: "区分依据",
  prediction: "预测",
  explanation: "解释",
  mode: "运行模式",
  engine_version: "引擎版本",
  discovery_status: "发现状态",
  actual_cost: "实际费用",
  restart_condition: "重启条件",
  category: "类别",
  visibility: "可见范围",
  version: "版本",
  generator: "生成者",
  reviewer: "审查者",
  discrimination: "区分性",
  duplication: "重复性",
  feasibility: "可行性",
  rebuttal: "反驳意见",
  record_id: "稳定记录编号",
  actor_ref: "记录主体",
  schema_version: "契约版本",
  mechanism: "机制",
  phenomenon: "现象",
  falsifier: "反驳条件",
  held_conditions: "保持条件",
  independence: "独立性条件",
  claim_class: "主张类别",
  minimum_units: "最低独立单位数",
  supports: "支持判据",
  challenges: "反驳判据",
  inconclusive: "未定判据",
  statistics: "统计要求",
  manifest_version_ref: "冻结 Manifest 版本引用",
  receipt_ref: "回执引用",
  actual_versions: "实际版本",
  model_version: "模型版本",
  subject: "研究对象",
  round_number: "轮次",
  study_event: "研究事件",
  run_ref: "运行引用",
  input_order: "输入排列",
  predicted: "主预测比较次数",
  rival: "竞争解释",
  rival_predicted: "竞争预测比较次数",
  authority: "授权依据",
  authorization_status: "授权状态",
  grant_ref: "授权引用",
  calls_used: "累计调用次数",
  call_limit: "调用次数上限",
  time_limit_seconds: "时间上限（秒）",
  deadline: "运行截止时间",
  parent_authority: "原授权依据",
  submission_state: "提交状态",
  slots_consumed: "已占用提交名额",
  confirmed_submissions: "已确认提交次数",
  submission_limit: "提交次数上限",
  submission_window: "授权时长",
  reserved_at: "预留时间",
  ended_at: "结束时间",
  stop_outcome: "停止回执",
  channel: "调用通道",
  request_ref: "请求引用",
  account_ref: "账户引用",
  coverage_ref: "覆盖依据",
  provider_receipt_ref: "提供方回执引用",
  input_tokens: "输入词元",
  cached_input_tokens: "缓存输入词元",
  output_tokens: "输出词元",
  reasoning_output_tokens: "推理输出词元",
  backend_requests: "后台调用次数",
  actual_model: "实际模型",
  orca_session_ref: "Orca 会话引用",
  orca_terminal_ref: "Orca 终端引用",
  thread_ref: "线程引用",
  turn_ref: "单轮引用",
  request_sha256: "请求 SHA-256",
  response_sha256: "回答 SHA-256",
  incremental_cost: "新增费用",
  prompt_version: "提示版本",
  finding_type: "成果类型",
  novelty_search: "创新性检索",
  contributions: "贡献来源",
  limits: "限制",
  reuse: "复用条件",
  lead_reason: "线索依据",
  lead_disposition: "线索处置",
  due_event: "到期事件",
  task_type: "任务类型",
  required_capabilities: "所需能力",
  allowed_tools: "允许的工具",
  policy_version: "策略版本",
  workflow_revision: "工作流版本",
  resources: "资源",
  output_schema_ref: "输出契约",
  scope: "范围",
  required_data_scope: "所需数据范围",
  dependency_refs: "依赖引用",
  prior_failure_refs: "历史失败引用",
  keep_conditions: "须保持条件",
  independent_conditions: "独立条件",
  delivery: "交付要求",
  validation: "验证要求",
  phase: "阶段",
  lease_required_for_context: "上下文需要租约",
  evidence_sha256: "证据摘要",
  analysis_sha256: "分析摘要",
  snapshot_sha256: "快照摘要",
  window_event: "窗口事件",
  independent_review_ref: "独立审查引用",
  allocation: "样本分配",
  intervention: "干预",
  denominator: "分母",
  independent_unit: "独立单位",
  blinding: "盲法",
  missing: "缺失处理",
  multiplicity: "多重检验",
  stopping: "停止规则",
  scoring: "评分规则",
  scoring_version: "评分版本",
  protocol_version: "协议版本",
  data_versions: "数据版本",
  fault: "故障",
  cohort: "分组",
  unit: "实验单位",
  length: "输入长度",
  order: "实验臂执行顺序",
  primary_prediction: "候选预测",
  competing_predictions: "竞争预测",
  arm: "实验臂",
  ticks: "执行步数",
  minimum_effect_bp: "最低效应（基点）",
  alpha_bp: "显著性水平（基点）",
  comparisons: "比较次数",
  planned_slots: "计划观测数",
  received_slots: "实际观测数",
  effective_units: "有效独立单位数",
  effect: "效应",
  interval: "效应区间",
  verdict: "科学方向",
  evp_analysis_sha256: "EVP 分析摘要",
  analysis_code_sha256: "分析代码摘要",
  validator_ref: "验证者引用",
  executor_ref: "执行者引用",
  permit_ref: "许可引用",
  artifact_ref: "工件版本引用",
  review_ref: "审查版本引用",
  hypothesis_ref: "假设版本引用",
};
export function Fields({ row, caption }: { row: Row; caption?: string }) {
  const { field, value, t } = useFormat();
  return (
    <table className="fields">
      <caption>{caption ?? t("Record fields", "记录字段")}</caption>
      <tbody>
        {Object.entries(row).map(([k, v]) => (
          <tr key={k}>
            <th scope="row">{field(k)}</th>
            <td>{value(v)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
export function Grid({
  rows,
  keys,
  caption,
}: {
  rows: Row[];
  keys: string[];
  caption: string;
}) {
  const { field, value } = useFormat();
  return (
    <div className="scroll" role="region" aria-label={caption} tabIndex={0}>
      <table>
        <caption>{caption}</caption>
        <thead>
          <tr>
            {keys.map((k) => (
              <th scope="col" key={k}>
                {field(k)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              {keys.map((k) => (
                <td key={k}>{value(row[k])}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
export function Equivalent({ rows }: { rows: Row[] }) {
  const { t } = useEssence();
  return (
    <details className="equivalent">
      <summary>
        {t("Equivalent table", "等价数据表")} ·{" "}
        {t("Rows on this page", "本页条数")} {rows.length}
      </summary>
      <Grid
        rows={rows}
        keys={Array.from(new Set(rows.flatMap((r) => Object.keys(r))))}
        caption={t("All fields in the current response", "本次响应的全部字段")}
      />
    </details>
  );
}
