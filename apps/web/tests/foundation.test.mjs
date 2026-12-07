import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { test } from "node:test";
import { URL } from "node:url";
import ts from "typescript";

// Resolve the app's extensionless imports the same way as the Next.js bundler.
const hooks = registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL?.endsWith(".ts") && /^\.\/\w+$/.test(specifier)) {
      return next(`${specifier}.ts`, context);
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (url.endsWith(".ts")) {
      return {
        format: "module",
        shortCircuit: true,
        source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
          compilerOptions: {
            module: ts.ModuleKind.ESNext,
            target: ts.ScriptTarget.ES2022,
          },
        }).outputText,
      };
    }
    return next(url, context);
  },
});
const {
  counterPanelFor,
  counterResultFor,
  discoveryFor,
  readFoundation,
  referencesTo,
  sameRecord,
} = await import("../app/foundation-reads.ts");
hooks.deregister();

const version = (kind, ref, revision, extra = {}) => ({
  kind,
  record_id: kind,
  version_ref: ref,
  revision,
  sha256: "0".repeat(64),
  actor_ref: "author",
  recorded_at: "2026-01-01T00:00:00Z",
  source_refs: [
    { id: "source", version: 1, sha256: "1".repeat(64), visibility: "private" },
  ],
  payload: { kind },
  withdrawn: false,
  links: [],
  ...extra,
});
const page = (records, next_cursor = null, receipts = []) => ({
  project_id: "project",
  goal_ref: "goal",
  title: "Goal",
  records,
  receipts,
  next_cursor,
});
const signal = () => new globalThis.AbortController().signal;

test("keeps historical plans and run receipts readable without a counter result", async () => {
  const plan = version("experiment_plan", "plan", 1);
  const manifest = version("research_manifest", "manifest", 1, {
    links: [{ role: plan.kind, version_ref: plan.version_ref }],
  });
  const legacy = {
    manifest_version_ref: manifest.version_ref,
    receipt_ref: "legacy",
    recorded_at: manifest.recorded_at,
    payload: { result: "Recorded by an earlier runtime" },
  };
  const data = await readFoundation(
    async () => page([plan, manifest], null, [legacy]),
    "project",
    "goal",
    1,
    null,
    signal(),
  );
  assert.equal(counterPanelFor(data.records.get(plan.version_ref)), undefined);
  assert.equal(counterResultFor(data.receipts[0]), undefined);
  assert.deepEqual(data.receipts, [legacy]);
  assert.deepEqual(referencesTo([...data.records.values()], plan), [manifest]);
});

test("rejects malformed counter payloads in the authorized response", async () => {
  const plan = version("experiment_plan", "plan", 1);
  const manifest = version("research_manifest", "manifest", 1);
  const receipt = {
    manifest_version_ref: manifest.version_ref,
    receipt_ref: "bad",
    recorded_at: manifest.recorded_at,
    payload: { counter_result: [] },
  };
  for (const response of [
    page([{ ...plan, payload: { ...plan.payload, counter_panel: "invalid" } }]),
    page([manifest], null, [receipt]),
  ]) {
    await assert.rejects(
      readFoundation(
        async () => response,
        "project",
        "goal",
        1,
        null,
        signal(),
      ),
      /INVALID_RESPONSE/,
    );
  }
});

test("does not invent a result for a manifest with empty or missing execution data", async () => {
  const manifest = version("research_manifest", "manifest", 1);
  const receipts = [null, {}].map((counter_result, index) => ({
    manifest_version_ref: manifest.version_ref,
    receipt_ref: `run-${index}`,
    recorded_at: manifest.recorded_at,
    payload: { counter_result, fault: "interrupted" },
  }));
  const data = await readFoundation(
    async (_view, input) =>
      input.cursor ? page([], null, receipts) : page([manifest], "append"),
    "project",
    "goal",
    2,
    null,
    signal(),
  );
  assert.deepEqual(data.receipts.map(counterResultFor), [undefined, undefined]);
  assert.deepEqual(data.receipts, receipts);
});

test("keeps observed zero, allocation, failure, and independent judgment on the exact manifest", async () => {
  const manifest = version("research_manifest", "frozen", 1);
  const counter_result = {
    version: "counter-intervention-result@1",
    manifest_ref: manifest.version_ref,
    cohort: "primary",
    planned_slots: 150,
    received_slots: 1,
    effective_units: 0,
    effect: null,
    interval: null,
    verdict: "inconclusive",
    observations: [{ unit: "n3", arm: "removed", value: 0, ticks: 3 }],
  };
  const receipt = {
    manifest_version_ref: manifest.version_ref,
    receipt_ref: "run",
    recorded_at: manifest.recorded_at,
    payload: { counter_result },
  };
  const read = (receipt) =>
    readFoundation(
      async () => page([manifest], null, [receipt]),
      "project",
      "goal",
      1,
      null,
      signal(),
    );
  const { receipts } = await read(receipt);
  const { observations, ...fields } = counter_result;
  assert.deepEqual(counterResultFor(receipts[0]), { fields, observations });
  await assert.rejects(
    read({ ...receipt, manifest_version_ref: "other" }),
    /INVALID_RESPONSE/,
  );
});

test("seeks a pinned version on a later goal page without replacing it with a newer revision", async () => {
  const earlier = version("research_manifest", "frozen-v1", 1, {
    withdrawn: true,
  });
  const latest = version("research_manifest", "frozen-v2", 2);
  const plan = version("experiment_plan", "plan", 1, {
    links: [{ role: "research_manifest", version_ref: earlier.version_ref }],
  });
  const receipt = {
    manifest_version_ref: earlier.version_ref,
    receipt_ref: "receipt",
    recorded_at: earlier.recorded_at,
    payload: { cost_units: "unknown" },
  };
  const requests = [];
  const result = await readFoundation(
    async (view, input) => {
      requests.push([view, input]);
      if (!input.cursor) return page([plan, latest], "next");
      return page([earlier], null, [receipt]);
    },
    "project",
    "goal",
    1,
    plan.links[0].version_ref,
    signal(),
  );
  assert.deepEqual(requests, [
    ["research_foundation", { ref: "goal" }],
    ["research_foundation", { ref: "goal", cursor: "next" }],
  ]);
  assert.equal(result.pages, 2);
  assert.equal(result.more, false);
  assert.equal(result.records.get(earlier.version_ref).withdrawn, true);
  assert.equal(result.records.get(latest.version_ref).revision, 2);
  assert.equal(sameRecord(earlier, latest), true);
  assert.deepEqual(result.receipts, [receipt]);
});

test("lists a legacy goal and preserves its empty detail", async () => {
  const item = {
    goal_ref: "goal",
    title: "Legacy goal",
    program_version_ref: null,
  };
  const list = await readFoundation(
    async (view, input) => {
      assert.equal(view, "research_foundation");
      assert.deepEqual(input, {});
      return { project_id: "project", items: [item], next_cursor: null };
    },
    "project",
    undefined,
    1,
    null,
    signal(),
  );
  assert.deepEqual(list.goals, [item]);
  const detail = await readFoundation(
    async () => page([]),
    "project",
    "goal",
    1,
    null,
    signal(),
  );
  assert.equal(detail.records.size, 0);
  assert.deepEqual(detail.receipts, []);
});

test("rejects a changed scope, repeated cursor or denied continuation without returning a partial graph", async () => {
  const initial = page([version("program", "program", 1)], "next");
  for (const continuation of [
    () => ({ ...page([]), project_id: "another-project" }),
    () => ({ ...page([]), goal_ref: "another-goal" }),
    () => initial,
    () => {
      throw new Error("SCOPE_DENIED");
    },
  ]) {
    await assert.rejects(
      readFoundation(
        async (_view, input) => (input.cursor ? continuation() : initial),
        "project",
        "goal",
        2,
        null,
        signal(),
      ),
      /INVALID_RESPONSE|SCOPE_DENIED/,
    );
  }
});

test("a fresh read does not retain a version or receipt removed from authorized results", async () => {
  const manifest = version("research_manifest", "frozen", 1);
  const read = async (records) =>
    readFoundation(
      async () => page(records),
      "project",
      "goal",
      1,
      "frozen",
      signal(),
    );
  assert.equal((await read([manifest])).records.has("frozen"), true);
  const changed = await read([]);
  assert.equal(changed.more, false);
  assert.equal(changed.records.has("frozen"), false);
  assert.deepEqual(changed.receipts, []);
});

const context = (ref, discovery) =>
  version("context_manifest", ref, 1, {
    record_id: ref,
    payload: {
      kind: "context_manifest",
      query: "Which observations disagree?",
      ...(discovery && { discovery }),
    },
  });

const candidate = {
  engine_version: "engine-v1",
  mode: "offline_synthetic",
  actual_cost: 0,
  status: "candidate",
  barrier: null,
};

const linkTo = (record) => ({
  role: record.kind,
  version_ref: record.version_ref,
});

test("keeps each round and each audit attached to its exact version across pages", async () => {
  const generated = context("round-a", candidate);
  const waiting = context("round-b", {
    ...candidate,
    status: "waiting",
    actual_cost: null,
    barrier: {
      category: "missing_method",
      reason: "No eligible intervention",
      restart_condition: "Register an eligible method",
    },
  });
  const legacy = context("legacy");
  const first = version("mechanism_hypothesis", "first-v1", 1, {
    record_id: "first",
    links: [linkTo(generated)],
  });
  const revised = { ...first, revision: 2, version_ref: "first-v2" };
  const rival = { ...first, record_id: "rival", version_ref: "rival-v1" };
  const review = (ref, disposition, target) =>
    version("hypothesis_review", ref, 1, {
      record_id: ref,
      links: [linkTo(target)],
      payload: { kind: "hypothesis_review", disposition, reviewer: ref },
    });
  const validation = review("validation", "retain", first);
  const redTeam = review("red-team", "reject", first);
  const rivalReview = review("rival-review", "revise", rival);
  const pages = {
    reviews: page([validation, rivalReview, redTeam, revised], "contexts"),
    contexts: page([generated, waiting, legacy]),
  };
  const data = await readFoundation(
    async (_view, input) =>
      pages[input.cursor] ?? page([first, rival], "reviews"),
    "project",
    "goal",
    1,
    generated.version_ref,
    signal(),
  );
  const records = [...data.records.values()];
  assert.equal(data.pages, 3);
  assert.equal(discoveryFor(data.records.get("round-a")).actual_cost, 0);
  assert.equal(discoveryFor(data.records.get("round-b")).actual_cost, null);
  assert.equal(
    discoveryFor(data.records.get("round-b")).barrier.restart_condition,
    "Register an eligible method",
  );
  assert.equal(discoveryFor(data.records.get("legacy")), undefined);
  assert.deepEqual(referencesTo(records, generated), [first, rival, revised]);
  assert.deepEqual(referencesTo(records, waiting), []);
  assert.deepEqual(referencesTo(records, first), [validation, redTeam]);
  assert.deepEqual(referencesTo(records, rival), [rivalReview]);
  assert.deepEqual(referencesTo(records, revised), []);
  assert.deepEqual(
    data.records.get("round-a").source_refs,
    generated.source_refs,
  );
});

test("fails closed on malformed discovery details", async () => {
  for (const discovery of [
    { ...candidate, actual_cost: "0" },
    { ...candidate, actual_cost: -1 },
    { ...candidate, actual_cost: 1 },
    { ...candidate, engine_version: "" },
    { ...candidate, status: "retain" },
    { ...candidate, mode: "live" },
    { ...candidate, barrier: { category: "resource" } },
  ]) {
    await assert.rejects(
      readFoundation(
        async () => page([context("round", discovery)]),
        "project",
        "goal",
        1,
        null,
        signal(),
      ),
      /INVALID_RESPONSE/,
    );
  }
});
