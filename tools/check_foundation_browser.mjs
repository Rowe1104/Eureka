// Normal Studio navigation using the verified session of check_studio_browser.mjs.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { writeFile } from "node:fs/promises";
import path from "node:path";

const labels = {
  program: "Program",
  research_unit: "Research question",
  mechanism_hypothesis: "Mechanism hypothesis",
  context_manifest: "Context manifest",
  hypothesis_review: "Hypothesis review",
  experiment_plan: "Experiment plan",
  research_manifest: "Frozen research manifest",
  evidence_profile: "Evidence requirements",
  research_finding: "Research finding",
};

export function verifyFoundationEntry(entry, expected) {
  assert.equal(entry.project_id, expected.project_id);
  assert.equal(
    entry.preview?.tested_candidate_sha,
    expected.tested_candidate_sha,
  );
  assert.equal(entry.preview.work_package, "WP-01");
  assert.equal(entry.preview.data_type, "synthetic");
  assert.equal(entry.preview.freshness, "current");
}

function label(record) {
  const { question, mechanism, summary, disposition, reviewer } =
    record.payload;
  const dispositions = {
    retain: "Retain",
    revise: "Revise",
    reject: "Reject",
    wait: "Wait",
  };
  return [
    labels[record.kind],
    "Revision " + record.revision,
    record.kind === "hypothesis_review" && dispositions[disposition],
    record.withdrawn && "Withdrawn",
    question || mechanism || reviewer || summary,
  ]
    .filter(Boolean)
    .join(" · ");
}

function only(rows, description) {
  assert.equal(rows.length, 1, "Expected one " + description);
  return rows[0];
}

export async function checkFoundation({
  expected,
  output,
  inspect,
  send,
  until,
}) {
  const goals = expected.goals;
  const { item, records, receipts } = only(
    goals.filter((g) => g.item.program_version_ref),
    "Program",
  );
  const legacy = only(
    goals.filter((g) => !g.item.program_version_ref),
    "legacy goal",
  ).item;
  const ofKind = (kind) => records.filter((r) => r.kind === kind);
  const typed = (kind) => only(ofKind(kind), kind);
  const version = (ref) =>
    only(
      records.filter((r) => r.version_ref === ref),
      "linked version",
    );
  const parent = (record, role) =>
    version(
      only(
        record.links.filter((l) => l.role === role),
        role,
      ).version_ref,
    );
  const review = typed("hypothesis_review");
  const reviewed = parent(review, "mechanism_hypothesis");
  const plan = typed("experiment_plan");
  const revised = parent(plan, "mechanism_hypothesis");
  assert.equal(reviewed.record_id, revised.record_id);
  assert(revised.revision > reviewed.revision);
  const rival = only(
    ofKind("mechanism_hypothesis").filter(
      (r) => r.record_id !== reviewed.record_id,
    ),
    "competitor",
  );
  const unit = parent(reviewed, "research_unit");
  const otherUnit = only(
    ofKind("research_unit").filter((r) => r.record_id !== unit.record_id),
    "second question",
  );
  const manifest = typed("research_manifest");
  const finding = typed("research_finding");
  assert(["negative", "derived"].includes(finding.payload.outcome));
  const receipt = only(
    receipts.filter((r) => r.manifest_version_ref === manifest.version_ref),
    "run receipt",
  );
  const steps = [];
  const screenshots = {};
  const bodyHas = (value) =>
    inspect("document.body.innerText.includes(" + JSON.stringify(value) + ")");
  const has = (text) => until(() => bodyHas(text), text);

  async function clickText(text) {
    await until(
      () =>
        inspect(
          "(() => { const buttons = [...document.querySelectorAll('button')].filter(b => " +
            "b.innerText.trim() === " +
            JSON.stringify(text) +
            "); " +
            "if (buttons.length !== 1 || buttons[0].disabled) return false; buttons[0].click(); return true })()",
        ),
      "unique visible button " + text,
    );
  }

  async function screenshot(name) {
    const { cssContentSize } = await send("Page.getLayoutMetrics");
    const { data } = await send("Page.captureScreenshot", {
      format: "png",
      captureBeyondViewport: true,
      clip: {
        x: 0,
        y: 0,
        width: cssContentSize.width,
        height: cssContentSize.height,
        scale: 1,
      },
    });
    const bytes = Buffer.from(data, "base64");
    const file = "foundation-" + name + ".png";
    await writeFile(path.join(output, file), bytes);
    screenshots[file] = createHash("sha256").update(bytes).digest("hex");
  }

  async function ensureRecord(record) {
    const contains = (value) =>
      "[...document.querySelectorAll('table.fields td')].some(c => c.innerText.trim() === " +
      JSON.stringify(value) +
      ")";
    await until(
      () =>
        inspect(
          contains(record.version_ref) + " && " + contains(record.sha256),
        ),
      "version and digest",
    );
    steps.push({
      kind: record.kind,
      version_ref: record.version_ref,
      revision: record.revision,
    });
  }

  async function visit(record, pinned = false) {
    await clickText(label(record) + (pinned ? " · " + record.version_ref : ""));
    await ensureRecord(record);
  }

  async function returnTo(record) {
    await clickText("Back");
    await ensureRecord(record);
  }

  // The fixture uses the default English UI of the new ephemeral Chromium profile.
  await until(
    () =>
      inspect(
        "(() => { const b = document.querySelector('button[data-group=timeline],button[data-group=goals]'); " +
          "if (!b) return false; b.click(); return true })()",
      ),
    "Research group",
  );
  await until(
    () =>
      inspect(
        "(() => { const b = document.querySelector('button[data-view=research_foundation]'); " +
          "if (!b) return false; b.click(); return true })()",
      ),
    "Research foundation view",
  );
  await clickText(legacy.title);
  await has(legacy.goal_ref);
  await has("No accessible frozen manifest.");
  await screenshot("legacy");
  await clickText("Back to goals");
  await clickText(item.title);
  await has(item.goal_ref);
  // Load the complete index so incoming references and older revisions are navigable.
  while (
    await inspect(
      "[...document.querySelectorAll('button')].some(b => b.innerText === 'Load more')",
    )
  ) {
    const before = await inspect(
      "document.querySelectorAll('ul.relations button').length",
    );
    await clickText("Load more");
    await until(
      () =>
        inspect(
          "document.querySelectorAll('ul.relations button').length > " +
            before +
            " || ![...document.querySelectorAll('button')].some(b => b.innerText === 'Load more')",
        ),
      "next index page",
    );
  }
  await screenshot("goal");
  const program = version(item.program_version_ref);
  await visit(program);
  await visit(otherUnit);
  await returnTo(program);
  await visit(unit);
  await visit(rival);
  await has(rival.payload.prediction);
  await returnTo(unit);
  await visit(reviewed);
  await visit(review);
  await visit(reviewed, true);
  await visit(revised);
  await has(revised.payload.prediction);
  for (const alternate of revised.payload.alternatives)
    await has(alternate.prediction);
  await screenshot("hypothesis");
  await visit(plan);
  await visit(manifest);
  await has(receipt.receipt_ref);
  await has(manifest.payload.code.sha256);
  await screenshot("manifest");
  await visit(parent(manifest, "evidence_profile"), true);
  await screenshot("profile");
  await returnTo(manifest);
  await visit(finding);
  await has(finding.payload.outcome);
  await screenshot("finding");
  return {
    legacy_goal: legacy.goal_ref,
    goal: item.goal_ref,
    steps,
    screenshots,
  };
}
