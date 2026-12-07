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
const { boundedStudyFor, hasBoundedStudy } =
  await import("../app/bounded-study.ts");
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

const bounded = (ref, detail, previous_version_ref = null, permission = {}) => {
  const record = context(ref);
  return {
    ...record,
    payload: {
      ...record.payload,
      bounded_study: {
        schema_version: "bounded-study@1",
        subject: "integer-insertion-sort@1",
        run_ref: "run",
        previous_version_ref,
        round_number: 0,
        permission,
        detail,
      },
    },
  };
};

test("keeps exact event history, actual observations and competing predictions on authorized pages", async () => {
  const trial = { length: 4, order: "descending" };
  const actual = { trial, comparisons: 6 };
  const proposal = {
    question: "How many comparisons does a descending order require?",
    explanation: "Each pair is compared",
    rival: "Only adjacent pairs are compared",
    predicted: 6,
    rival_predicted: 3,
    trial,
    falsifier: "A different measured comparison count",
  };
  const observed = bounded("observation", {
    event: "observed",
    observations: [actual],
  });
  const judged = bounded(
    "judgment",
    {
      event: "judged",
      judgment: { proposal, actual, verdict: "primary_only" },
    },
    observed.version_ref,
  );
  const data = await readFoundation(
    async (_view, input) =>
      input.cursor ? page([observed]) : page([judged], "older"),
    "project",
    "goal",
    1,
    "observation",
    signal(),
  );
  const result = boundedStudyFor(data.records.get("judgment"));
  assert.equal(result.previous_version_ref, "observation");
  assert.equal(result.proposal.question, proposal.question);
  assert.equal(result.proposal.predicted, 6);
  assert.equal(result.proposal.rival_predicted, 3);
  assert.equal(result.verdict, "primary_only");
  assert.deepEqual(result.actual, { ...trial, comparisons: 6 });
  assert.deepEqual(
    boundedStudyFor(data.records.get("observation")).observations,
    [result.actual],
  );
});

test("distinguishes source, missing usage, unknown cost and explicit zero usage", () => {
  const permission = {
    authority: "C1-129",
    status: "engineering_only",
    calls_used: 0,
    call_limit: 8,
    time_limit_seconds: 1800,
    deadline: "2026-12-07T00:30:00Z",
  };
  const wait = (receipt) =>
    boundedStudyFor(
      bounded(
        "wait",
        {
          event: "waiting",
          reason: "Usage needs reconciliation",
          restart_condition: "Reconcile the request",
          receipt,
        },
        "judgment",
        permission,
      ),
    );
  const unknown = wait({
    request_ref: "request",
    channel: "product_gpt",
    disposition: "unknown",
    incremental_cost: 0,
    private_input: "must never be presented",
  });
  assert.deepEqual(unknown.permission, { ...permission, grant_ref: undefined });
  assert.equal(unknown.receipt.channel, "product_gpt");
  assert.equal(unknown.receipt.disposition, "unknown");
  assert.equal(unknown.receipt.incremental_cost, undefined);
  assert.equal(unknown.receipt.input_tokens, undefined);
  assert.equal(Object.hasOwn(unknown.receipt, "private_input"), false);
  assert.equal(unknown.waiting.restart_condition, "Reconcile the request");
  const unsent = wait({
    channel: "product_gpt",
    disposition: "not_sent",
    incremental_cost: 0,
    input_tokens: 0,
    output_tokens: 0,
  });
  assert.equal(unsent.receipt.disposition, "not_sent");
  assert.equal(unsent.receipt.incremental_cost, 0);
  assert.equal(unsent.receipt.input_tokens, 0);
  const engineering = wait({
    channel: "engineering_double",
    disposition: "settled",
    provider_receipt_ref: "provider",
    incremental_cost: 0,
  });
  assert.equal(engineering.receipt.channel, "engineering_double");
  assert.equal(engineering.receipt.provider_receipt_ref, "provider");
});

test("preserves legacy and incomplete records without treating missing details as zero", () => {
  const legacy = context("legacy");
  assert.equal(hasBoundedStudy(legacy), false);
  assert.equal(boundedStudyFor(legacy), undefined);
  const partial = bounded("partial", { event: "waiting" }, null, {
    calls_used: null,
    deadline: null,
  });
  const result = boundedStudyFor(partial);
  assert.equal(result.event, "waiting");
  assert.equal(result.permission.calls_used, undefined);
  assert.equal(result.permission.deadline, undefined);
  assert.equal(result.waiting.restart_condition, undefined);
  assert.equal(result.receipt, undefined);
  partial.payload.bounded_study = {
    schema_version: "future",
    internal: "hidden",
  };
  assert.equal(hasBoundedStudy(partial), true);
  assert.equal(boundedStudyFor(partial), undefined);
});

test("keeps Orca reservations, confirmed submissions and whole-turn usage distinct", async () => {
  const permission = {
    authority: "C1-130-e1529",
    parent_authority: "C1-129",
    channel: "orca_codex",
    scope: "global_trial",
    submission_limit: 1,
    time_limit_seconds: 1800,
    deadline: "2026-01-01T00:30:00Z",
    calls_used: 7,
    call_limit: 8,
  };
  const reserved = {
    state: "reserved",
    slots_consumed: 1,
    confirmed_submissions: null,
    request_ref: "request",
    request_sha256: "a".repeat(64),
    reserved_at: "2026-01-01T00:00:00Z",
    account_ref: "example-account",
    coverage_ref: "example-coverage",
    usage: { backend_requests: null, incremental_cost: null },
  };
  const single = (ref, detail, turn, previous) => {
    const record = bounded(ref, detail, previous, permission);
    Object.assign(record.payload.bounded_study, {
      schema_version: "bounded-study@2",
      turn,
    });
    return record;
  };
  const original = single("reserved", { event: "orca_turn" }, reserved, null);
  const waiting = single(
    "unknown",
    {
      event: "waiting",
      reason: "Submission outcome unknown",
      restart_condition: "Reconcile the original turn",
    },
    { ...reserved, state: "send_unknown", stop_outcome: "unknown" },
    "reserved",
  );
  const answered = single(
    "answer",
    { event: "orca_turn" },
    {
      ...reserved,
      state: "answered",
      confirmed_submissions: 1,
      actual_model: "example-codex",
      orca_session_ref: "example-session",
      orca_terminal_ref: "example-terminal",
      thread_ref: "example-thread",
      turn_ref: "example-turn",
      ended_at: "2026-01-01T00:01:00Z",
      response_sha256: "b".repeat(64),
      stop_outcome: "not_needed",
      usage: {
        input_tokens: 32,
        cached_input_tokens: 0,
        output_tokens: 8,
        reasoning_output_tokens: 0,
        backend_requests: null,
        incremental_cost: 0,
      },
    },
    "reserved",
  );
  const data = await readFoundation(
    async (_view, input) =>
      input.cursor ? page([original]) : page([waiting, answered], "older"),
    "project",
    "goal",
    1,
    "reserved",
    signal(),
  );
  const unknown = boundedStudyFor(data.records.get("unknown"));
  assert.equal(unknown.permission, undefined);
  assert.deepEqual(unknown.orca.permission, {
    authority: permission.authority,
    parent_authority: permission.parent_authority,
    channel: permission.channel,
    scope: permission.scope,
    submission_limit: 1,
    time_limit_seconds: 1800,
    deadline: permission.deadline,
  });
  assert.equal(unknown.orca.turn.state, "send_unknown");
  assert.equal(unknown.orca.turn.slots_consumed, 1);
  assert.equal(unknown.orca.turn.confirmed_submissions, undefined);
  assert.equal(unknown.orca.turn.usage.incremental_cost, undefined);
  assert.equal(unknown.orca.turn.usage.backend_requests, undefined);
  assert.equal(unknown.orca.turn.stop_outcome, "unknown");
  assert.equal(
    unknown.waiting.restart_condition,
    "Reconcile the original turn",
  );
  const answer = boundedStudyFor(data.records.get("answer"));
  assert.equal(answer.orca.turn.confirmed_submissions, 1);
  assert.equal(Object.hasOwn(answer.orca.turn.source, "account_ref"), false);
  assert.equal(answer.orca.turn.source.orca_session_ref, "example-session");
  assert.equal(answer.orca.turn.source.turn_ref, "example-turn");
  assert.equal(answer.orca.turn.source.response_sha256, "b".repeat(64));
  assert.deepEqual(answer.orca.turn.usage, {
    input_tokens: 32,
    cached_input_tokens: 0,
    output_tokens: 8,
    reasoning_output_tokens: 0,
    backend_requests: undefined,
    incremental_cost: 0,
  });
  const prior = boundedStudyFor(data.records.get(answer.previous_version_ref));
  assert.equal(prior.event, "orca_turn");
  assert.equal(prior.orca.turn.state, "reserved");
  assert.equal(prior.orca.turn.confirmed_submissions, undefined);
  const notSubmitted = boundedStudyFor(
    single(
      "preflight",
      { event: "orca_turn" },
      {
        state: "not_submitted",
        slots_consumed: 0,
        confirmed_submissions: 0,
      },
      null,
    ),
  );
  assert.equal(notSubmitted.orca.turn.slots_consumed, 0);
  assert.equal(notSubmitted.orca.turn.confirmed_submissions, 0);
});
