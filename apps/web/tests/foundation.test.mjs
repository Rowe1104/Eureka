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
const { readFoundation, sameRecord } =
  await import("../app/foundation-reads.ts");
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
