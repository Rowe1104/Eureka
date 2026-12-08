"use client";
import Link from "next/link";
import {
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import type { ProcessEdge, ProcessNode, ResearchProcess } from "./display-data";
import { useEssence } from "./essence";
import { ResearchPathView } from "./research-path-view";
import "./research-process.css";

const phases = [
  {
    label: ["Questions", "研究问题"],
    kinds: [
      "goal",
      "program",
      "research_unit",
      "context_manifest",
      "observation_window",
    ],
  },
  {
    label: ["Competing hypotheses", "竞争假设"],
    kinds: [
      "mechanism_hypothesis",
      "competing_hypothesis",
      "hypothesis_review",
    ],
  },
  {
    label: ["Experiments", "实验"],
    kinds: ["experiment_plan", "evidence_profile", "research_manifest", "task"],
  },
  { label: ["Results & decisions", "结果与决策"], kinds: [] },
] as const;

const relationshipLabels: Record<string, [string, string]> = {
  goal_record: ["Program for goal", "目标下的计划"],
  version_link: ["Research version reference", "研究版本引用"],
  previous_round: ["Previous research round", "上一轮研究"],
  manifest_receipt: ["Receipt for frozen manifest", "冻结清单回执"],
  task_receipt: ["Receipt for recorded run", "对应运行回执"],
  result_source: ["Result cited by finding", "成果引用此结果"],
  goal_intent: ["Decision for goal", "目标下的决策"],
  round_candidate: ["Candidate in decision round", "决策轮候选"],
  compiled_task: ["Task compiled from intent", "由意图编译的任务"],
  decision_permit: ["Permit issued by decision", "决策发出的许可"],
  workflow_dependency: ["Workflow dependency", "工作流依赖"],
  validated_output: ["Validated task output", "通过验证的任务输出"],
  event_cause: ["Recorded triggering event", "已记录的触发事件"],
  competing_explanation: [
    "Alternative in the same version",
    "同版本的竞争解释",
  ],
};

function phaseOf(node: ProcessNode) {
  if (node.kind === "context_manifest" && node.round !== null) {
    if (node.state === "observed" || node.state === "judged") return 3;
    if (node.state === "proposed") return 1;
    if (node.state === "waiting" || node.state === "timed_out") return 3;
  }
  const index = phases.findIndex((phase) =>
    (phase.kinds as readonly string[]).includes(node.kind),
  );
  return index < 0 ? 3 : index;
}

function outcome(node: ProcessNode) {
  if (node.kind === "task" && ["ready", "created"].includes(node.state))
    return "waiting";
  return node.result ?? node.state;
}

type Wire = ProcessEdge & { path: string };

function mapWires(root: HTMLDivElement, edges: ProcessEdge[]): Wire[] {
  const bounds = root.getBoundingClientRect();
  const positions = new Map(
    Array.from(root.querySelectorAll<HTMLElement>("[data-node-key]")).map(
      (element) => [element.dataset.nodeKey, element.getBoundingClientRect()],
    ),
  );
  return edges.flatMap((edge) => {
    const a = positions.get(edge.source);
    const b = positions.get(edge.target);
    if (!a || !b) return [];
    const ay = a.top - bounds.top + a.height / 2;
    const by = b.top - bounds.top + b.height / 2;
    const sameLane = Math.abs(a.left - b.left) < 3;
    const forward = a.left <= b.left;
    const ax = (sameLane || !forward ? a.left : a.right) - bounds.left;
    const bx = (sameLane || forward ? b.left : b.right) - bounds.left;
    const middle = sameLane ? ax - 10 : (ax + bx) / 2;
    return [
      {
        ...edge,
        path: `M ${ax} ${ay} C ${middle} ${ay}, ${middle} ${by}, ${bx} ${by}`,
      },
    ];
  });
}

export function ResearchProcessGraph({
  graph,
  chooseGoal,
  pinNode,
  nodeTitle,
  kind,
  state,
  renderDetails,
}: {
  graph: ResearchProcess;
  chooseGoal: (ref: string) => void;
  pinNode: (ref: string) => void;
  nodeTitle: (node: ProcessNode) => string;
  kind: (value: string) => string;
  state: (value: string) => string;
  renderDetails: (node: ProcessNode) => ReactNode;
}) {
  const { t } = useEssence();
  const id = useId();
  const drawing = useRef<HTMLDivElement>(null);
  const lastTrigger = useRef<HTMLButtonElement>(null);
  const [selectedKey, setSelectedKey] = useState<string>();
  const [expanded, setExpanded] = useState(false);
  const [paths, setPaths] = useState<Wire[]>([]);
  const byKey = new Map(graph.nodes.map((node) => [node.key, node]));
  const selected = selectedKey ? byKey.get(selectedKey) : undefined;
  const related = selected
    ? graph.edges.filter(
        ({ source, target }) =>
          source === selected.key || target === selected.key,
      )
    : [];
  const incoming = new Map<string, ProcessEdge[]>();
  for (const edge of graph.edges) {
    const group = incoming.get(edge.target) ?? [];
    group.push(edge);
    incoming.set(edge.target, group);
  }
  useEffect(() => {
    const root = drawing.current;
    if (!root) return;
    let frame: number;
    function schedule() {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (root) setPaths(mapWires(root, graph.edges));
      });
    }
    const observer = new ResizeObserver(schedule);
    observer.observe(root);
    root
      .querySelectorAll("[data-node-key]")
      .forEach((item) => observer.observe(item));
    schedule();
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [graph, selectedKey, expanded]);

  function pick(node: ProcessNode, trigger: HTMLButtonElement) {
    lastTrigger.current = trigger;
    pinNode(node.ref);
    setSelectedKey(node.key);
  }

  function relationTitle(edge: ProcessEdge) {
    const label = relationshipLabels[edge.kind];
    return label ? t(...label) : edge.kind;
  }
  const lanes = phases
    .map((phase, index) => ({
      phase,
      nodes: graph.nodes
        .filter((node) => phaseOf(node) === index)
        .sort(
          (a, b) =>
            (a.at ?? "").localeCompare(b.at ?? "") ||
            a.key.localeCompare(b.key),
        ),
    }))
    .filter((lane) => lane.nodes.length);

  return (
    <div className="research-process">
      {graph.goals.length > 1 && (
        <div className="process-toolbar">
          <label>
            {t("Research goal", "研究目标")}
            <select
              value={graph.goal_ref ?? ""}
              onChange={(event) => chooseGoal(event.target.value)}
            >
              {graph.goals.map((goal) => (
                <option value={goal.ref} key={goal.ref}>
                  {goal.title ?? t("Research goal", "研究目标")}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}
      <ResearchPathView
        graph={graph}
        controls={id + "-detail"}
        selectedKey={selectedKey}
        pick={pick}
        pin={pinNode}
        title={nodeTitle}
        state={state}
      />
      {graph.nodes.length > 0 && (
        <>
          <button
            type="button"
            className="process-expand"
            aria-expanded={expanded}
            aria-controls={id + "-full"}
            onClick={() => setExpanded(!expanded)}
          >
            {expanded
              ? t("Hide full graph", "收起完整过程图")
              : t("Branches and full graph", "查看分支和完整过程图")}
            <span aria-hidden="true">{expanded ? " −" : " ↗"}</span>
          </button>
          <div id={id + "-full"} hidden={!expanded}>
            {expanded && (
              <>
                <div
                  className="process-legend"
                  aria-label={t("Relationship legend", "关系图例")}
                >
                  <span>{t("Recorded reference", "已记录引用")}</span>
                  <span>{t("Recorded trigger", "已记录触发")}</span>
                </div>
                <div
                  className="process-drawing"
                  ref={drawing}
                  style={{ "--process-columns": lanes.length } as CSSProperties}
                >
                  <svg aria-hidden="true" className="process-wires">
                    <defs>
                      <marker
                        id={id}
                        markerWidth="6"
                        markerHeight="6"
                        refX="6"
                        refY="3"
                        orient="auto"
                      >
                        <path d="M0 0L6 3L0 6Z" fill="context-stroke" />
                      </marker>
                    </defs>
                    {paths.map((edge) => (
                      <path
                        key={`${edge.source}:${edge.target}:${edge.kind}`}
                        d={edge.path}
                        data-relation={edge.relation}
                        data-active={
                          selectedKey === edge.source ||
                          selectedKey === edge.target
                        }
                        markerEnd={`url(#${id})`}
                      />
                    ))}
                  </svg>
                  {lanes.map(({ phase, nodes }) => (
                    <section key={phase.label[0]} className="process-lane">
                      <h3>{t(phase.label[0], phase.label[1])}</h3>
                      {nodes.map((node) => (
                        <div className="process-node-block" key={node.key}>
                          <button
                            type="button"
                            className="process-node"
                            data-node-key={node.key}
                            data-node-kind={node.kind}
                            data-current={node.key === graph.latest_key}
                            aria-pressed={selectedKey === node.key}
                            aria-controls={id + "-detail"}
                            onFocus={() => pinNode(node.ref)}
                            onClick={(event) => pick(node, event.currentTarget)}
                          >
                            <span className="process-node-kind">
                              {kind(node.kind)}
                              {node.round !== null && (
                                <>
                                  {" "}
                                  · {t("Round", "轮次")} {node.round}
                                </>
                              )}
                            </span>
                            <strong>{nodeTitle(node)}</strong>
                            <span
                              className="process-node-state"
                              data-state={outcome(node)}
                            >
                              {state(outcome(node))}
                              {node.agents > 0 && (
                                <span className="process-agent">
                                  {" "}
                                  · {t("Working Agents", "工作中 Agent")}{" "}
                                  {node.agents}
                                </span>
                              )}
                            </span>
                          </button>
                          {incoming.has(node.key) && (
                            <ul className="process-mobile-relations">
                              {incoming.get(node.key)?.map((edge) => {
                                const source = byKey.get(edge.source);
                                if (!source) return null;
                                return (
                                  <li
                                    key={edge.source + ":" + edge.kind}
                                    title={nodeTitle(source)}
                                  >
                                    {edge.relation === "causation"
                                      ? t("Triggered by", "触发自")
                                      : t("Linked to", "关联")}{" "}
                                    · {nodeTitle(source)}
                                  </li>
                                );
                              })}
                            </ul>
                          )}
                        </div>
                      ))}
                    </section>
                  ))}
                </div>
                {graph.truncated && (
                  <p className="process-limit">
                    <Link href="/research/timeline">
                      {t(
                        "More versions in the research timeline",
                        "在研究时间线查看更多版本",
                      )}{" "}
                      →
                    </Link>
                  </p>
                )}
              </>
            )}
          </div>
          <aside
            id={id + "-detail"}
            className="process-inspector"
            aria-label={t("Research record details", "科研记录详情")}
            hidden={!selected}
          >
            {selected && (
              <>
                <div className="process-inspector-controls">
                  <button
                    type="button"
                    onClick={() => {
                      setSelectedKey(undefined);
                      lastTrigger.current?.focus();
                    }}
                  >
                    {t("Close details", "关闭详情")}
                  </button>
                </div>
                {renderDetails(selected)}
                <Link href={`/research/${selected.view}/${selected.ref}`}>
                  {t("Open exact record", "查看精确记录")} →
                </Link>
                {related.length > 0 && (
                  <div className="process-relations">
                    <h3>{t("Recorded relationships", "已记录关系")}</h3>
                    <ul>
                      {related.map((edge) => {
                        const counterpart = byKey.get(
                          edge.source === selected.key
                            ? edge.target
                            : edge.source,
                        );
                        return (
                          <li
                            key={`${edge.source}:${edge.target}:${edge.kind}`}
                          >
                            <span>{relationTitle(edge)}</span>{" "}
                            {counterpart && (
                              <button
                                type="button"
                                onClick={() => setSelectedKey(counterpart.key)}
                              >
                                {nodeTitle(counterpart)}
                              </button>
                            )}
                            <small>
                              {t("Source record", "来源记录")} ·{" "}
                              <code>{edge.evidence_ref}</code>
                            </small>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                )}
              </>
            )}
          </aside>
        </>
      )}
    </div>
  );
}
