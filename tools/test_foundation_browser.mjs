import assert from "node:assert/strict";
import test from "node:test";
import { verifyFoundationEntry } from "./check_foundation_browser.mjs";

const expected = { project_id: "p" };
const entry = { project_id: "p", data_type: "synthetic", can_read_goals: true };

test("research entry binds the authorized synthetic project without build details", () => {
  verifyFoundationEntry(entry, expected);
  for (const override of [
    { data_type: "real" },
    { can_read_goals: false },
    { preview: {} },
  ]) {
    assert.throws(() =>
      verifyFoundationEntry({ ...entry, ...override }, expected),
    );
  }
  assert.throws(() =>
    verifyFoundationEntry({ ...entry, project_id: "other" }, expected),
  );
});
