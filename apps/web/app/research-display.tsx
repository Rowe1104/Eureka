"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import {
  agentStates,
  catalog,
  DisplayError,
  isCatalogView,
  legacyViews,
  readDisplay,
  type AgentCounts,
  type CatalogView,
  type DetailValue,
  type Entry,
  type Snapshot,
} from "./display-data";
import { useEssence } from "./essence";
import { KnowledgeSearch } from "./knowledge";
import { ResearchProcessGraph } from "./research-process";
import "./research-display.css";

type Copy = Record<string, [string, string]>;

const kinds: Copy = {
  "Task.Created": ["Task created", "已创建任务"],
  "Task.Ready": ["Task ready", "任务就绪"],
  "Task.Claimed": ["Agent claimed a task", "Agent 已领取任务"],
  "Task.Started": ["Agent started a run", "Agent 已开始执行"],
  "Task.Submitted": ["Result submitted", "结果已提交"],
  "Task.Completed": ["Result accepted", "结果已验收"],
  "Task.Rejected": ["Result rejected", "结果被拒绝"],
  "Task.Cancelled": ["Task cancelled", "任务已取消"],
  "Task.Failed": ["Run failed", "执行失败"],
  "Task.RetryScheduled": ["Retry scheduled", "已安排重试"],
  "Task.ValidationStarted": ["Validation started", "已开始验证"],
  "Hypothesis.Proposed": ["Hypothesis proposed", "已提出假设"],
  "Lead.Revised": ["Claim revised", "已修订主张"],
  "Knowledge.Updated": ["Knowledge updated", "已更新知识"],
  "Observation.Registered": ["Observation recorded", "已登记观测"],
  "Artifact.Validated": ["Artifact validated", "已验证工件"],
  "Analysis.Recorded": ["Analysis recorded", "已记录分析"],
  goal: ["Research goal", "研究目标"],
  claim: ["Claim", "主张"],
  program: ["Research program", "研究计划"],
  research_unit: ["Research question", "研究问题"],
  context_manifest: ["Research context", "研究上下文"],
  mechanism_hypothesis: ["Mechanism hypothesis", "机制假设"],
  competing_hypothesis: ["Competing hypothesis", "竞争假设"],
  observation: ["Observation", "观测"],
  hypothesis_review: ["Hypothesis review", "假设审查"],
  experiment_plan: ["Experiment plan", "实验方案"],
  research_manifest: ["Frozen research manifest", "冻结研究清单"],
  evidence_profile: ["Evidence requirements", "证据要求"],
  research_finding: ["Research finding", "研究成果"],
  receipt: ["Execution receipt", "执行回执"],
  judgment: ["Research judgment", "研究判断"],
  analysis: ["Analysis", "分析"],
  task: ["Research task", "科研任务"],
  decision: ["Research decision", "研究决策"],
  decision_round: ["Decision round", "决策轮次"],
  knowledge: ["Knowledge revision", "知识修订"],
  observation_window: ["Observation window", "观测窗口"],
  budget_account: ["Budget account", "预算账户"],
  research_protocol: ["Research protocol", "科研协议"],
  confirmation_protocol: ["Blinded confirmation protocol", "盲评确认协议"],
  configured_method: ["Configured method", "已配置方法"],
  method_candidate: ["Method candidate", "候选方法"],
  strategy: ["Research strategy", "科研策略"],
};

const states: Copy = {
  waiting: ["Waiting", "等待"],
  recorded: ["Recorded", "已记录"],
  frozen: ["Frozen", "已冻结"],
  candidate: ["Candidate", "候选"],
  rejected: ["Rejected", "已拒绝"],
  failed: ["Failed", "失败"],
  withdrawn: ["Withdrawn", "已撤回"],
  retracted: ["Retracted", "已撤回"],
  superseded: ["Superseded", "已替代"],
  pending_review: ["Pending review", "待审"],
  review_required: ["Review required", "需重新审查"],
  review_rejected: ["Review rejected", "审查未通过"],
  published: ["Published", "已发布"],
  reviewed: ["Reviewed", "已审查"],
  retain: ["Retained", "保留"],
  revise: ["Needs revision", "需修订"],
  reject: ["Rejected", "已拒绝"],
  wait: ["Waiting", "等待"],
  open: ["Open", "进行中"],
  paused: ["Paused", "已暂停"],
  pending: ["Pending", "待处理"],
  selected: ["Selected", "已选择"],
  ready: ["Ready", "就绪"],
  created: ["Created", "已创建"],
  claimed: ["Claimed", "已认领"],
  leased: ["Leased", "已认领"],
  running: ["Running", "执行中"],
  working: ["Working", "工作中"],
  submitted: ["Awaiting validation", "等待验证"],
  validating: ["Validating", "验证中"],
  accepted: ["Accepted", "已验收"],
  cancelled: ["Cancelled", "已取消"],
  retry: ["Waiting to retry", "等待重试"],
  sealed: ["Blind materials sealed", "盲评材料封存"],
  active: ["Active", "已生效"],
  configured: ["Configured", "已配置"],
  historical: ["Historical", "历史版本"],
  compiled: ["Compiled", "已编译"],
  missing_method: ["Waiting for method", "等待方法"],
  missing_budget: ["Waiting for budget", "等待预算"],
  needs_discriminator: ["Waiting for a discriminating test", "等待区分性检验"],
  dependency_blocked: ["Waiting for dependencies", "等待依赖"],
  freeze_required: ["Waiting for freeze", "等待冻结"],
  supports: ["Supports", "支持"],
  challenges: ["Challenges", "挑战"],
  inconclusive: ["Inconclusive", "结论未定"],
  observed: ["Observed", "已观测"],
  negative: ["Negative result", "负结果"],
  execution_failed: ["Execution failed", "执行失败"],
  incomplete: ["Incomplete", "未完成"],
  proposed: ["Proposed", "已提案"],
  judged: ["Judged", "已判断"],
  answered: ["Answered", "已回执"],
  not_submitted: ["Awaiting submission", "等待提交"],
  send_unknown: ["Submission unknown", "提交状态未知"],
  timed_out: ["Timed out", "已超时"],
  stopped: ["Stopped", "已停止"],
  support: ["Supports", "支持"],
  challenge: ["Challenges", "挑战"],
};

function useLabels() {
  const { t, language } = useEssence();
  const label = (copy: Copy, value: string) => {
    const translation = copy[value];
    return translation ? t(...translation) : value.replaceAll("_", " ");
  };
  return {
    kind: (value: string) => label(kinds, value),
    state: (value: string) => label(states, value.toLowerCase()),
    time: (value: string) =>
      new Intl.DateTimeFormat(language, {
        dateStyle: "medium",
        timeStyle: "medium",
      }).format(new Date(value)),
  };
}

function AgentBar({ counts }: { counts?: AgentCounts }) {
  const { t } = useEssence();
  return (
    <div className="agent-bar" aria-label={t("Agent status", "Agent 状态")}>
      <Link href="/research/agents">{t("Research Agents", "研究 Agent")}</Link>
      <dl>
        {Object.entries(agentStates).map(([state, title]) => (
          <div key={state} data-agent-state={state}>
            <dt>{t(title[0], title[1])}</dt>
            <dd>{counts?.[state as keyof AgentCounts] ?? "—"}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function detailHref(view: CatalogView | "live", row: Entry) {
  if (view === "live" || view === "timeline") {
    if (row.kind.startsWith("Task.")) view = "events";
    else if (
      row.related_view === "evidence" ||
      row.related_view === "knowledge"
    )
      view = "events";
    else if (row.kind === "judgment") view = "publications";
    else if (row.kind === "receipt") view = "receipts";
    else if (row.goal_ref) view = "foundation";
    else view = "evidence";
  }
  return `/research/${view}/${row.ref}`;
}

const fieldLabels: Copy = {
  summary: ["Summary", "摘要"],
  question: ["Research question", "研究问题"],
  scope: ["Scope", "适用范围"],
  claim_id: ["Claim", "主张"],
  claim_revision: ["Claim revision", "主张修订"],
  first_observed_at: ["First observed", "首次观测"],
  proposal_reason: ["Proposal rationale", "提案依据"],
  reason: ["Reason", "理由"],
  mechanism: ["Mechanism", "机制"],
  phenomenon: ["Phenomenon", "现象"],
  prediction: ["Prediction", "预测"],
  falsifier: ["Falsifier", "反驳条件"],
  alternatives: ["Competing explanations", "竞争解释"],
  comparisons: ["Candidate comparison", "候选对比"],
  visible_summary: ["Context summary", "上下文摘要"],
  outcome: ["Outcome", "结果"],
  task_type: ["Task family", "任务族"],
  task_state: ["Task state", "任务状态"],
  observations: ["Registered observations", "已登记观测"],
  unit_ref: ["Unit", "单位"],
  limit: ["Limit", "额度"],
  available: ["Available", "可用余额"],
  spent: ["Spent", "已花费"],
  held: ["Held", "已占用"],
  unknown_held: ["Unknown within held", "占用中未结算"],
  account_kind: ["Account type", "账户类型"],
  window_ref: ["Window", "窗口"],
  starts_at: ["Starts", "开始时间"],
  ends_at: ["Ends", "结束时间"],
  precision_digits: ["Decimal places", "小数位"],
  protocol_ref: ["Protocol", "协议"],
  strategy_version: ["Strategy revision", "策略修订"],
  estimated_cost: ["Estimated cost", "预计成本"],
  cost_units: ["Used units", "实际用量"],
  cohort: ["Run group", "运行分组"],
  planned_slots: ["Planned observations", "计划观测"],
  received_slots: ["Recorded observations", "实际观测"],
  effective_units: ["Effective units", "有效单位"],
  aggregate_effect: ["Aggregate effect", "汇总效应"],
};

function titleFor(row: Entry) {
  if (row.kind === "receipt") return undefined;
  return (
    row.details.question ??
    row.details.visible_summary ??
    row.details.mechanism ??
    row.details.summary ??
    row.details.protocol_ref
  );
}

const listFields: Record<string, string[]> = {
  budget_account: [
    "unit_ref",
    "limit",
    "available",
    "spent",
    "held",
    "unknown_held",
  ],
  decision: ["proposal_reason", "reason", "outcome"],
  decision_round: ["ranker", "strategy_version", "cost_unit"],
  knowledge: ["scope"],
  observation_window: ["subject_config", "subject_version", "observations"],
};

function FactList({
  fields,
  keys,
}: {
  fields: Entry["details"];
  keys?: string[];
}) {
  const { t } = useEssence();
  const { time } = useLabels();
  function describe(key: string, value: DetailValue) {
    if (typeof value === "string" && key.endsWith("_at")) return time(value);
    if (!Array.isArray(value)) return value;
    if (key === "alternatives" || key === "comparisons")
      return (
        <ul>
          {value.map((item, index) => (
            <li key={index}>
              {typeof item === "string"
                ? item
                : Object.entries(item)
                    .map(([name, value]) => {
                      const label = fieldLabels[name];
                      return `${label ? t(label[0], label[1]) : name} ${value}`;
                    })
                    .join(" · ")}
            </li>
          ))}
        </ul>
      );
    return value.join(" · ");
  }
  const present = (keys ?? Object.keys(fields)).filter((key) =>
    Object.hasOwn(fields, key),
  );
  if (!present.length) return null;
  return (
    <dl className="display-facts">
      {present.map((key) => {
        const label = fieldLabels[key];
        return (
          <div key={key}>
            <dt>{label ? t(label[0], label[1]) : key.replaceAll("_", " ")}</dt>
            <dd>{describe(key, fields[key])}</dd>
          </div>
        );
      })}
    </dl>
  );
}

function EntryList({
  rows,
  view,
}: {
  rows: Entry[];
  view: CatalogView | "live";
}) {
  const { t } = useEssence();
  const { kind, state, time } = useLabels();
  if (!rows.length)
    return (
      <p className="display-empty">
        {t("No research records yet.", "暂无研究记录。")}
      </p>
    );
  return (
    <ol className="display-entries">
      {rows.map((row) => (
        <li key={row.kind + ":" + row.ref}>
          {row.at && <time dateTime={row.at}>{time(row.at)}</time>}
          <div>
            <Link href={detailHref(view, row)}>
              {typeof titleFor(row) === "string"
                ? String(titleFor(row))
                : kind(row.kind)}
            </Link>
            {view !== "live" && listFields[row.kind] && (
              <FactList fields={row.details} keys={listFields[row.kind]} />
            )}
            {row.result && <p data-result={row.result}>{state(row.result)}</p>}
          </div>
          <span className="display-state" data-state={row.state}>
            {state(row.state)}
          </span>
        </li>
      ))}
    </ol>
  );
}

export function LiveResearch() {
  const { t } = useEssence();
  const { kind, state, time } = useLabels();
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [offline, setOffline] = useState(false);
  const [goal, setGoal] = useState<string>();
  const activeGoal = useRef<string | undefined>(undefined);
  const pinnedNode = useRef<string | undefined>(undefined);
  useEffect(() => {
    const session = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let active = false;
    async function poll() {
      if (active || session.signal.aborted) return;
      clearTimeout(timer);
      active = true;
      try {
        const data = await readDisplay("live", session.signal, {
          goal: goal ?? activeGoal.current,
          pin: pinnedNode.current,
        });
        if (session.signal.aborted || !navigator.onLine) return;
        if (data.process?.goal_ref) activeGoal.current = data.process.goal_ref;
        setSnapshot(data);
        setOffline(false);
      } catch {
        if (session.signal.aborted) return;
        setSnapshot(undefined);
        setOffline(true);
      } finally {
        active = false;
        if (!session.signal.aborted) timer = setTimeout(poll, 4000);
      }
    }
    function disconnected() {
      setSnapshot(undefined);
      setOffline(true);
    }
    void poll();
    window.addEventListener("online", poll);
    window.addEventListener("offline", disconnected);
    return () => {
      session.abort();
      clearTimeout(timer);
      window.removeEventListener("online", poll);
      window.removeEventListener("offline", disconnected);
    };
  }, [goal]);
  return (
    <section className="wrap live-research" aria-labelledby="live-title">
      <AgentBar counts={snapshot?.agents} />
      <div className="live-header">
        <div>
          <h2 id="live-title">{t("Research live", "研究直播")}</h2>
          <p className="live-connection" role="status">
            <span data-connected={Boolean(snapshot)} aria-hidden="true" />
            {offline
              ? t("Disconnected · retrying", "直播已断线，正在重连")
              : snapshot
                ? t("Connected", "已连接")
                : t("Connecting…", "正在连接…")}
          </p>
          {snapshot && (
            <time className="display-asof" dateTime={snapshot.as_of}>
              {time(snapshot.as_of)}
            </time>
          )}
        </div>
        <Link href="/research/timeline">
          {t("Activity history", "研究历史")} →
        </Link>
      </div>
      {snapshot?.process && (
        <ResearchProcessGraph
          graph={snapshot.process}
          chooseGoal={(ref) => {
            pinnedNode.current = undefined;
            setGoal(ref);
          }}
          pinNode={(ref) => {
            pinnedNode.current = ref;
          }}
          nodeTitle={(node) => {
            if (node.details.cohort === "primary")
              return t("Primary result", "主试结果");
            if (node.details.cohort === "replication")
              return t("Replication result", "复验结果");
            if (node.kind === "decision_round" && node.revision)
              return `${t("Decision round", "决策轮次")} ${node.revision}`;
            return String(
              titleFor(node) ?? node.details.explanation ?? kind(node.kind),
            );
          }}
          kind={kind}
          state={state}
          time={time}
          renderDetails={(node) => <EntryDetail row={node} />}
        />
      )}
    </section>
  );
}

const groups: [string, string, CatalogView[]][] = [
  [
    "Research",
    "研究",
    [
      "projects",
      "goals",
      "foundation",
      "receipts",
      "timeline",
      "events",
      "decisions",
      "rounds",
    ],
  ],
  [
    "Evidence",
    "证据",
    ["evidence", "coverage", "knowledge", "publications", "methods"],
  ],
  [
    "Activity",
    "运行",
    ["tasks", "operations", "diagnostics", "budget", "executors", "agents"],
  ],
];

export function ResearchIndex() {
  const { t } = useEssence();
  useEffect(() => {
    const oldView = window.location.hash.slice(1);
    if (Object.hasOwn(legacyViews, oldView))
      window.location.replace("/research/" + legacyViews[oldView]);
  }, []);
  return (
    <article className="wrap public-page research-catalog">
      <h1>{t("Research", "研究")}</h1>
      <p className="lede">
        {t(
          "Follow research from question to evidence.",
          "沿着问题、决策和证据查看科研进展。",
        )}
      </p>
      {groups.map(([en, zh, views]) => (
        <section key={en} className="research-group">
          <h2>{t(en, zh)}</h2>
          <ul>
            {views.map((view) => (
              <li key={view}>
                <Link href={`/research/${view}`}>
                  {t(catalog[view][0], catalog[view][1])} →
                </Link>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </article>
  );
}

function EntryDetail({ row }: { row: Entry }) {
  const { t } = useEssence();
  const { kind, time, state } = useLabels();
  return (
    <section className="display-detail">
      <h2>
        {typeof titleFor(row) === "string"
          ? String(titleFor(row))
          : kind(row.kind)}
      </h2>
      <dl>
        <dt>{t("Status", "状态")}</dt>
        <dd>{state(row.state)}</dd>
        {row.at && (
          <>
            <dt>{t("Recorded", "记录时间")}</dt>
            <dd>
              <time dateTime={row.at}>{time(row.at)}</time>
            </dd>
          </>
        )}
        {row.result && (
          <>
            <dt>{t("Visible result", "可见结果")}</dt>
            <dd>{state(row.result)}</dd>
          </>
        )}
        <dt>{t("Record reference", "记录引用")}</dt>
        <dd>
          <code>{row.ref}</code>
        </dd>
        {row.revision && (
          <>
            <dt>{t("Version", "版本")}</dt>
            <dd>{row.revision}</dd>
          </>
        )}
      </dl>
      <FactList fields={row.details} />
      {row.related_view &&
        row.related_ref &&
        isCatalogView(row.related_view) && (
          <Link href={`/research/${row.related_view}/${row.related_ref}`}>
            {t(catalog[row.related_view][0], catalog[row.related_view][1])} →
          </Link>
        )}
      {row.kind === "goal" && (
        <p>
          <Link href={`/research/foundation?goal=${row.ref}`}>
            {t("Research versions for this goal", "该目标的研究版本")} →
          </Link>
        </p>
      )}
      {row.kind === "research_manifest" && (
        <p>
          <Link href={`/research/receipts?goal=${row.goal_ref ?? ""}`}>
            {t("Run receipts for this goal", "该目标的运行回执")} →
          </Link>
        </p>
      )}
      {row.links.length > 0 && (
        <section
          className="display-links"
          aria-label={t("Related records", "关联记录")}
        >
          <h3>{t("Related records", "关联记录")}</h3>
          <ul>
            {row.links.map(({ view, ref }) => (
              <li key={view + ":" + ref}>
                <Link href={`/research/${view}/${ref}`}>
                  {t(catalog[view][0], catalog[view][1])} · <code>{ref}</code>
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}
    </section>
  );
}

const countLabels: Copy = {
  waiting: ["Waiting tasks", "等待任务"],
  ready: ["Ready tasks", "就绪任务"],
  validating: ["Awaiting validation", "等待验证"],
  failed: ["Failed or rejected tasks", "失败或被拒绝的任务"],
  configured_executors: ["Configured executors", "已配置执行器"],
  admitting_executors: ["Enabled profiles", "已启用配置"],
};

export function DisplayPage({
  view,
  recordRef: ref,
  goal,
  claim,
  source,
}: {
  view: CatalogView;
  recordRef?: string;
  goal?: string;
  claim?: string;
  source?: string;
}) {
  const router = useRouter();
  const { t } = useEssence();
  const { time, state } = useLabels();
  const [offset, setOffset] = useState(0);
  const [request, setRequest] = useState(0);
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [error, setError] = useState<number>();
  useEffect(() => {
    const session = new AbortController();
    readDisplay(view, session.signal, {
      ref,
      goal,
      offset,
      claim,
      source,
    })
      .then((data) => {
        if (session.signal.aborted) return;
        if (view === "projects" && ref && data.project_ref !== ref)
          setError(404);
        else setSnapshot(data);
      })
      .catch((e: unknown) => {
        if (!session.signal.aborted)
          setError(e instanceof DisplayError ? e.status : 503);
      });
    return () => session.abort();
  }, [view, ref, goal, offset, request, claim, source]);
  function load(next: number) {
    setSnapshot(undefined);
    setError(undefined);
    setOffset(next);
    setRequest((value) => value + 1);
  }
  return (
    <article className="wrap public-page research-catalog">
      <Link href={ref ? `/research/${view}` : "/research"}>
        ← {ref ? t(catalog[view][0], catalog[view][1]) : t("Research", "研究")}
      </Link>
      <h1>{t(catalog[view][0], catalog[view][1])}</h1>
      {view === "knowledge" && !ref && (
        <KnowledgeSearch
          filters={{ claim_ref: claim, source_ref: source }}
          search={(filters) => {
            const query = new URLSearchParams();
            if (filters.claim_ref) query.set("claim", filters.claim_ref);
            if (filters.source_ref) query.set("source", filters.source_ref);
            router.push(
              "/research/knowledge" + (query.size ? "?" + query : ""),
            );
          }}
          history={(record) =>
            router.push("/research/knowledge/" + encodeURIComponent(record))
          }
        />
      )}
      {error !== undefined ? (
        <p role="status">
          {error === 404
            ? t("Research record unavailable.", "此研究记录不可用。")
            : t("Research data disconnected.", "研究数据已断线。")}
          {error !== 404 && (
            <button onClick={() => load(offset)}>{t("Retry", "重试")}</button>
          )}
        </p>
      ) : snapshot ? (
        <>
          <p className="display-asof">
            {t("Updated", "更新时间")} ·{" "}
            <time dateTime={snapshot.as_of}>{time(snapshot.as_of)}</time>
          </p>
          {view === "projects" && (
            <section className="display-detail">
              <h2>{t("Research project", "研究项目")}</h2>
              <p>{state(snapshot.project_state)}</p>
              {ref ? (
                <>
                  <p>
                    <code>{snapshot.project_ref}</code>
                  </p>
                  <Link href="/research/goals">{t(...catalog.goals)} →</Link>
                </>
              ) : (
                <Link href={`/research/projects/${snapshot.project_ref}`}>
                  {t("Project details", "项目详情")} →
                </Link>
              )}
            </section>
          )}
          {snapshot.agents && <AgentBar counts={snapshot.agents} />}
          {snapshot.counts && (
            <dl className="display-totals">
              {Object.entries(snapshot.counts).map(([key, value]) => (
                <div key={key}>
                  <dt>{t(...(countLabels[key] ?? [key, key]))}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          )}
          {ref && snapshot.items[0] ? (
            <EntryDetail row={snapshot.items[0]} />
          ) : (
            !["projects", "agents", "executors", "operations"].includes(
              view,
            ) && <EntryList rows={snapshot.items} view={view} />
          )}
          {(offset > 0 || snapshot.next_offset !== null) && (
            <nav className="display-pagination" aria-label={t("Pages", "分页")}>
              {offset > 0 && (
                <button onClick={() => load(Math.max(0, offset - 24))}>
                  {t("Previous", "上一页")}
                </button>
              )}
              {snapshot.next_offset !== null && (
                <button onClick={() => load(snapshot.next_offset!)}>
                  {t("Next", "下一页")}
                </button>
              )}
            </nav>
          )}
        </>
      ) : (
        <p role="status">
          {t("Reading research records…", "正在读取研究记录…")}
        </p>
      )}
    </article>
  );
}
