import assert from "node:assert/strict";
import { test } from "node:test";
import { chooseResearchPath } from "../app/research-path.ts";

function node(key, kind, order, state = "recorded", details = {}) {
  return {
    key,
    kind,
    state,
    details,
    ref: key,
    at: `2026-12-08T00:00:${String(order).padStart(2, "0")}Z`,
  };
}
function edge(source, target, kind, relation = "reference") {
  return { source, target, kind, relation, evidence_ref: target };
}
function example() {
  return {
    goal_ref: "g",
    latest_key: "next",
    nodes: [
      node("g", "goal", 0),
      node("p", "program", 1),
      node("q", "research_unit", 2),
      node("h", "mechanism_hypothesis", 3),
      node("plan", "experiment_plan", 4),
      node("m", "research_manifest", 5),
      node("task", "task", 6, "accepted"),
      node("main", "receipt", 7, "recorded", { cohort: "primary" }),
      node("rep", "receipt", 8, "recorded", { cohort: "replication" }),
      node("next", "decision_round", 9, "waiting"),
      node("new-h", "mechanism_hypothesis", 10),
    ],
    edges: [
      edge("g", "p", "goal_record"),
      edge("p", "q", "version_link"),
      edge("q", "h", "version_link"),
      edge("q", "new-h", "version_link"),
      edge("h", "plan", "version_link"),
      edge("plan", "m", "version_link"),
      edge("m", "main", "manifest_receipt"),
      edge("m", "rep", "manifest_receipt"),
      edge("task", "main", "task_receipt"),
      edge("task", "next", "event_cause", "causation"),
    ],
  };
}

test("the frozen path includes both verifiable receipts and its actual next-round trigger", () => {
  const path = chooseResearchPath(example());
  assert.deepEqual(
    [
      path.question,
      path.explanation,
      path.experiment,
      path.primary,
      path.replication,
      path.decision,
    ].map((step) => step.node.key),
    ["g", "h", "plan", "main", "rep", "next"],
  );
  assert.equal(path.currentFrom, "primary");
  assert.deepEqual(
    path.explanation.evidence.map((edge) => edge.kind),
    ["goal_record", "version_link", "version_link"],
  );
  assert.equal(path.experiment.evidence[0].source, "h");
  assert.equal(path.decision.evidence[0].relation, "causation");
});

test("a nearby record cannot replace a missing source or establish a trigger", () => {
  const graph = example();
  graph.edges = graph.edges.filter(
    (relation) => relation.target !== "rep" && relation.target !== "next",
  );
  const path = chooseResearchPath(graph);
  assert.equal(path.replication.node, undefined);
  assert.equal(path.decision.node, undefined);
  assert.equal(path.current.key, "next");
  assert.equal(path.currentFrom, undefined);
});

test("a frozen plan does not prove a missing link from the question", () => {
  const graph = example();
  graph.edges = graph.edges.filter((entry) => entry.target !== "q");
  const path = chooseResearchPath(graph);
  assert.equal(path.explanation.node.key, "h");
  assert.deepEqual(path.explanation.evidence, []);
  assert.equal(path.experiment.evidence[0].source, "h");
});

test("the actual leased task takes priority over a historical waiting round", () => {
  const graph = example();
  graph.nodes.push(node("running", "task", 4, "leased"));
  assert.equal(chooseResearchPath(graph).current.key, "running");
});

test("a goal-linked task remains visible when the following waiting round is newer", () => {
  const graph = example();
  graph.nodes = [
    node("g", "goal", 0),
    node("intent", "decision", 1),
    { ...node("failed", "task", 2, "submitted"), result: "execution_failed" },
    node("next", "decision_round", 3, "waiting"),
  ];
  graph.edges = [
    edge("g", "intent", "goal_intent"),
    edge("intent", "failed", "compiled_task"),
  ];
  const path = chooseResearchPath(graph);
  assert.equal(path.current.key, "next");
  assert.equal(path.experiment.node.result, "execution_failed");
  assert.deepEqual(
    path.experiment.evidence.map((edge) => edge.kind),
    ["goal_intent", "compiled_task"],
  );
  assert.equal(path.primary.node, undefined);
});
