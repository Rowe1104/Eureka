import assert from "node:assert/strict";
import test from "node:test";
import { verifyFoundationEntry } from "./check_foundation_browser.mjs";

const expected = { project_id: "p", tested_candidate_sha: "a".repeat(40) };
const entry = {
  project_id: "p",
  preview: {
    tested_candidate_sha: expected.tested_candidate_sha,
    work_package: "WP-01",
    data_type: "synthetic",
    freshness: "current",
  },
};

test("end-of-navigation entry binds the same project, candidate and fresh package", () => {
  verifyFoundationEntry(entry, expected);
  for (const override of [
    { tested_candidate_sha: "b".repeat(40) },
    { freshness: "stale" },
    { data_type: "research" },
    { work_package: "WP-00" },
  ]) {
    assert.throws(() =>
      verifyFoundationEntry(
        { ...entry, preview: { ...entry.preview, ...override } },
        expected,
      ),
    );
  }
  assert.throws(() =>
    verifyFoundationEntry({ ...entry, project_id: "other" }, expected),
  );
});
