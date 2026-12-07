"""CI job receipts, planning and safe export regression tests."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"


def test_ci_plan_emits_na_receipts_and_requires_actual_merge_parents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    stage = importlib.import_module("ci_stage")
    payload = tmp_path / "event.json"
    payload.write_text(
        json.dumps({"pull_request": {"base": {"sha": "base"}, "head": {"sha": "head"}}})
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(payload))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "candidate")
    refs = {"HEAD": "candidate", "HEAD^1": "base", "HEAD^2": "head"}
    monkeypatch.setattr(stage, "git_rev_parse", refs.__getitem__)
    monkeypatch.setattr(stage, "git_changed_files", lambda *_: ["README.md"])
    plan = tmp_path / "verification"
    output = tmp_path / "output"
    stage.plan_candidate(plan, output, False)
    assert "run_l2=false" in output.read_text()
    rows = [json.loads(file.read_text()) for file in (plan / "na").glob("*.json")]
    assert {r["job"] for r in rows} == {
        j["job"]
        for j in json.loads((plan / "plan.json").read_text())["jobs"]
        if j["requirement"] == "NOT_APPLICABLE"
    }
    assert all(r["conclusion"] == "not_applicable" and r["reason"] for r in rows)
    with pytest.raises(ValueError, match="manual"):
        stage.plan_candidate(tmp_path / "long", output, True)
    refs["HEAD^1"] = "stale"
    with pytest.raises(ValueError, match="parents"):
        stage.identity()


def test_junit_export_drops_captured_material_and_preserves_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    runner = importlib.import_module("run_integration")
    source = tmp_path / "raw.xml"
    target = tmp_path / "safe.xml"
    source.write_text(
        '<testsuites><testsuite tests="1"><testcase classname="test_ci" name="failure"><failure message="SECRET">SECRET</failure><system-out>SECRET</system-out></testcase></testsuite></testsuites>'
    )
    runner.export_junit(source, target)
    result = target.read_text()
    assert "SECRET" not in result
    assert "system-out" not in result
    assert 'classname="test_ci"' in result
    assert "<failure" in result
