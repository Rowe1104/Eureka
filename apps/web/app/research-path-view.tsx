import type { ProcessEdge, ProcessNode, ResearchProcess } from "./display-data";
import { useEssence } from "./essence";
import { chooseResearchPath } from "./research-path";

export function ResearchPathView({
  graph,
  selectedKey,
  controls,
  pick,
  pin,
  title,
  state,
}: {
  graph: ResearchProcess;
  selectedKey?: string;
  controls: string;
  pick: (node: ProcessNode, element: HTMLButtonElement) => void;
  pin: (ref: string) => void;
  title: (node: ProcessNode) => string;
  state: (value: string) => string;
}) {
  const { t } = useEssence();
  const path = chooseResearchPath(graph);
  const current = path.current;
  const currentDecision = current?.kind === "decision_round";
  const currentTask = current?.kind === "task";
  const waiting =
    current?.state === "waiting" ||
    (currentTask && ["ready", "created", "retry"].includes(current.state));
  const working = currentTask && ["leased", "running"].includes(current.state);
  const failed =
    current?.state === "failed" || current?.result === "execution_failed";
  const comparisons = current?.details.comparisons;
  const duplicates =
    Array.isArray(comparisons) &&
    comparisons.length > 0 &&
    comparisons.every(
      (candidate) =>
        typeof candidate !== "string" && candidate.reason === "duplicate",
    );
  const outcome = current?.result ?? (waiting ? "waiting" : current?.state);
  const linkedEvidence = path.currentFrom
    ? path.decision.evidence[0]
    : undefined;

  function relation(edge: ProcessEdge | undefined) {
    if (!edge) return undefined;
    return edge.relation === "causation"
      ? t("Recorded trigger", "已记录触发")
      : t("Recorded reference", "已记录引用");
  }

  function stage(
    role: string,
    label: string,
    node: ProcessNode | undefined,
    content: string | undefined,
    source?: ProcessEdge,
    note?: string,
  ) {
    return node ? (
      <button
        type="button"
        className="path-stage"
        data-path-role={role}
        data-linked={Boolean(source)}
        data-node-key={node.key}
        data-node-kind={node.kind}
        aria-controls={controls}
        aria-pressed={selectedKey === node.key}
        onFocus={() => pin(node.ref)}
        onClick={(event) => pick(node, event.currentTarget)}
      >
        <span className="path-stage-label">{label}</span>
        <strong>{content ?? title(node)}</strong>
        {(source || note) && (
          <small>{[note, relation(source)].filter(Boolean).join(" · ")}</small>
        )}
      </button>
    ) : (
      <div className="path-stage path-stage-missing" data-path-role={role}>
        <span className="path-stage-label">{label}</span>
        <strong>{t("Link not recorded", "关联未知")}</strong>
      </div>
    );
  }

  function resultSummary(node?: ProcessNode) {
    if (!node) return undefined;
    const { received_slots: observed, planned_slots: total } = node.details;
    const result = state(node.result ?? node.state);
    return observed !== undefined && total !== undefined
      ? t(
          `${result} · ${observed}/${total} observations`,
          `${result} · ${observed}/${total} 条观测`,
        )
      : result;
  }

  const runStatus = current
    ? currentDecision && current.revision
      ? t(`Decision round ${current.revision}`, `第 ${current.revision} 轮决策`)
      : waiting || working
        ? title(current)
        : `${title(current)} · ${state(outcome ?? current.state)}`
    : t("No research stages recorded yet.", "暂无已记录的研究环节。");
  const waitReason =
    waiting && currentDecision
      ? duplicates
        ? t(
            "Recorded candidates repeated earlier work. No new task authorized.",
            "本轮候选重复，未发放新任务许可",
          )
        : t("No new task authorized in this round.", "本轮未发放新任务许可")
      : waiting && currentTask
        ? t("Waiting for a worker.", "等待 Agent 领取任务")
        : undefined;
  const agentStatus =
    currentTask && current.agents > 0
      ? t(
          `${current.agents} working Agent`,
          `${current.agents} 个 Agent 工作中`,
        )
      : undefined;
  const nextLabel =
    path.currentFrom && linkedEvidence
      ? linkedEvidence.relation === "causation"
        ? path.currentFrom === "primary"
          ? t("Triggered by primary task", "主试任务触发")
          : t("Triggered by replication task", "复验任务触发")
        : path.currentFrom === "primary"
          ? t("Linked through primary intent", "经主试意图关联")
          : t("Linked through replication intent", "经复验意图关联")
      : undefined;
  const taskAsExperiment =
    path.experiment.node?.kind === "task" ? path.experiment.node : undefined;

  return (
    <section
      className="path-overview"
      aria-label={t("Current research path", "当前研究路径")}
    >
      <div
        className="path-focus"
        data-tone={
          failed
            ? "failed"
            : waiting
              ? "waiting"
              : working
                ? "working"
                : "neutral"
        }
      >
        <span>
          {waiting
            ? t("Waiting now", "正在等待")
            : working
              ? t("Working now", "正在执行")
              : t("Latest stage", "最近环节")}
        </span>
        {current ? (
          <button
            type="button"
            data-path-role="current"
            data-node-key={current.key}
            aria-controls={controls}
            aria-pressed={selectedKey === current.key}
            onFocus={() => pin(current.ref)}
            onClick={(event) => pick(current, event.currentTarget)}
          >
            {runStatus}
          </button>
        ) : (
          <strong>{runStatus}</strong>
        )}
        {(nextLabel || waitReason || agentStatus) && (
          <p>
            {[waitReason, agentStatus, nextLabel]
              .filter(Boolean)
              .join(t(" · ", " · "))}
          </p>
        )}
      </div>

      {path.question.node && (
        <div className="path-stages">
          {stage(
            "question",
            t("Research question", "研究问题"),
            path.question.node,
            undefined,
          )}
          {stage(
            "hypothesis",
            t("Explanation under test", "检验解释"),
            path.explanation.node,
            typeof path.explanation.node?.details.mechanism === "string"
              ? path.explanation.node.details.mechanism
              : undefined,
            path.explanation.evidence[0],
            path.explanation.node && !path.explanation.evidence.length
              ? t("Question link not recorded", "问题关联未知")
              : undefined,
          )}
          {stage(
            "experiment",
            taskAsExperiment
              ? t("Experiment task", "实验任务")
              : t("Selected experiment", "选定实验"),
            path.experiment.node,
            typeof path.experiment.node?.details.method_version === "string"
              ? path.experiment.node.details.method_version
              : undefined,
            path.experiment.evidence[0],
            taskAsExperiment
              ? state(taskAsExperiment.result ?? taskAsExperiment.state)
              : path.manifest.node
                ? path.experiment.evidence.length
                  ? t("Frozen", "已冻结")
                  : t(
                      "Frozen · explanation link unknown",
                      "已冻结 · 解释关联未知",
                    )
                : t("Freeze link not recorded", "冻结关联未知"),
          )}
          <div
            className="path-results"
            role="group"
            aria-label={t("Observed results", "观测结果")}
          >
            {stage(
              "primary",
              t("Primary observation", "主试观测"),
              path.primary.node,
              resultSummary(path.primary.node),
              path.primary.evidence[0],
            )}
            {stage(
              "replication",
              t("Independent replication", "独立复验"),
              path.replication.node,
              resultSummary(path.replication.node),
              path.replication.evidence[0],
            )}
          </div>
          {path.decision.node?.key !== current?.key &&
            stage(
              "decision",
              t("Follow-up decision", "随后决策"),
              path.decision.node,
              undefined,
              path.decision.evidence[0],
            )}
        </div>
      )}
    </section>
  );
}
