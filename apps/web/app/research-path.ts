import type { ProcessEdge, ProcessNode, ResearchProcess } from "./display-data";

type Step = {
  node?: ProcessNode;
  evidence: ProcessEdge[];
};

export type ResearchPath = {
  question: Step;
  explanation: Step;
  experiment: Step;
  manifest: Step;
  primary: Step;
  replication: Step;
  decision: Step;
  current?: ProcessNode;
  currentFrom?: "primary" | "replication";
};

function recency(a: ProcessNode, b: ProcessNode) {
  return (b.at ?? "").localeCompare(a.at ?? "") || a.key.localeCompare(b.key);
}

export function chooseResearchPath(graph: ResearchProcess): ResearchPath {
  const nodes = new Map(graph.nodes.map((node) => [node.key, node]));
  const latest = (test: (node: ProcessNode) => boolean) =>
    graph.nodes.filter(test).sort(recency)[0];
  const attach = (node?: ProcessNode, evidence: ProcessEdge[] = []): Step => ({
    node,
    evidence,
  });
  const back = (
    node: ProcessNode | undefined,
    relation: string,
    kind: string,
  ) => {
    const matches = graph.edges
      .flatMap((edge) => {
        const source = nodes.get(edge.source);
        return edge.target === node?.key &&
          edge.kind === relation &&
          source?.kind === kind
          ? [{ source, edge }]
          : [];
      })
      .sort((a, b) => recency(a.source, b.source));
    return matches.length
      ? attach(matches[0].source, [matches[0].edge])
      : attach();
  };
  const forward = (
    node: ProcessNode | undefined,
    relation: string,
    test: (node: ProcessNode) => boolean,
  ) => {
    const matches = graph.edges
      .flatMap((edge) => {
        const target = nodes.get(edge.target);
        return edge.source === node?.key &&
          edge.kind === relation &&
          target &&
          test(target)
          ? [{ target, edge }]
          : [];
      })
      .sort((a, b) => recency(a.target, b.target));
    return matches.length
      ? attach(matches[0].target, [matches[0].edge])
      : attach();
  };
  const task = latest(
    (node) =>
      node.kind === "task" && ["running", "leased"].includes(node.state),
  );
  const recentReceipt = latest((node) => node.kind === "receipt");
  const workingReceipt = forward(
    task,
    "task_receipt",
    (node) => node.kind === "receipt",
  );
  let manifest = back(
    workingReceipt.node ?? recentReceipt,
    "manifest_receipt",
    "research_manifest",
  );
  const goal = graph.goal_ref ? nodes.get(graph.goal_ref) : undefined;
  const program = forward(
    goal,
    "goal_record",
    (node) => node.kind === "program",
  );
  const unit = forward(
    program.node,
    "version_link",
    (node) => node.kind === "research_unit",
  );
  let explanation = forward(
    unit.node,
    "version_link",
    (node) => node.kind === "mechanism_hypothesis",
  );
  let experiment = forward(
    explanation.node,
    "version_link",
    (node) => node.kind === "experiment_plan",
  );

  if (manifest.node) {
    // Follow the exact receipt's frozen source, even if a newer proposal exists.
    experiment = back(manifest.node, "version_link", "experiment_plan");
    explanation = back(experiment.node, "version_link", "mechanism_hypothesis");
  } else {
    manifest = forward(
      experiment.node,
      "version_link",
      (node) => node.kind === "research_manifest",
    );
  }
  const unitOfExplanation = back(
    explanation.node,
    "version_link",
    "research_unit",
  );
  const programOfUnit = back(unitOfExplanation.node, "version_link", "program");
  const goalOfProgram = back(programOfUnit.node, "goal_record", "goal");
  const testedBy = graph.edges.find(
    (edge) =>
      edge.kind === "version_link" &&
      edge.source === explanation.node?.key &&
      edge.target === experiment.node?.key,
  );
  // The connector for each visible stage must witness the relationship to
  // the preceding stage, including intermediate records omitted from the cards.
  explanation = attach(
    explanation.node,
    goal && goalOfProgram.node?.key === goal.key
      ? [
          ...goalOfProgram.evidence,
          ...programOfUnit.evidence,
          ...unitOfExplanation.evidence,
        ]
      : [],
  );
  experiment = attach(experiment.node, testedBy ? [testedBy] : []);
  const primary = forward(
    manifest.node,
    "manifest_receipt",
    (node) => node.kind === "receipt" && node.details.cohort !== "replication",
  );
  const replication = forward(
    manifest.node,
    "manifest_receipt",
    (node) => node.kind === "receipt" && node.details.cohort === "replication",
  );
  const receipts = [
    { role: "primary" as const, step: primary },
    { role: "replication" as const, step: replication },
  ];
  const completedAt = [primary.node?.at, replication.node?.at]
    .filter(Boolean)
    .sort()
    .at(-1);
  const after = (node: ProcessNode) =>
    node.kind === "decision_round" &&
    Boolean(completedAt && node.at && node.at >= completedAt);
  const linkedRounds = receipts
    .flatMap(({ role, step }) => {
      const run = back(step.node, "task_receipt", "task");
      const triggered = forward(run.node, "event_cause", after);
      if (triggered.node) return [{ step: triggered, role }];
      const intent = back(run.node, "compiled_task", "decision");
      const referenced = forward(intent.node, "round_candidate", after);
      return referenced.node ? [{ step: referenced, role }] : [];
    })
    .sort((a, b) => recency(a.step.node!, b.step.node!));
  const next = linkedRounds[0];
  const latestNode = graph.latest_key ? nodes.get(graph.latest_key) : undefined;
  const waitingTask = latest(
    (node) =>
      node.kind === "task" &&
      ["ready", "created", "retry"].includes(node.state),
  );
  const current = task ?? waitingTask ?? latestNode ?? next?.step.node;
  if (!experiment.node) {
    const standaloneTask =
      task ?? waitingTask ?? latest((node) => node.kind === "task");
    const intent = back(standaloneTask, "compiled_task", "decision");
    const owner = back(intent.node, "goal_intent", "goal");
    if (goal && owner.node?.key === goal.key)
      experiment = attach(standaloneTask, [
        ...owner.evidence,
        ...intent.evidence,
      ]);
  }
  const question = attach(goal, program.evidence);

  return {
    question,
    explanation,
    experiment,
    manifest,
    primary,
    replication,
    decision: next?.step ?? attach(),
    current,
    currentFrom: current?.key === next?.step.node?.key ? next?.role : undefined,
  };
}
