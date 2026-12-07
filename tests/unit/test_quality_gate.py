"""Unit and negative-case tests for the fail-closed Eureka Quality Gate."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"

BASE_SHA = "42019d9bdfcd296090a11c340976cb42b09ea8ce"
HEAD_SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
CANDIDATE_SHA = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _load(name: str) -> ModuleType:
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location(f"eureka_{name}", TOOLS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _results_for_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for job in plan["jobs"]:
        conclusion = "success" if job["requirement"] == "REQUIRED" else "not_applicable"
        rows.append(
            {
                "job": job["job"],
                "conclusion": conclusion,
                "tested_candidate_sha": plan["tested_candidate_sha"],
                "source_head_sha": plan["source_head_sha"],
                "base_sha": plan["base_sha"],
                "event_name": plan["event_name"],
                "reason": job["reason"],
            }
        )
    return rows


def test_quality_gate_passes_docs_only_and_code_plans_on_merge_candidate() -> None:
    impact = _load("change_impact")
    gate = _load("quality_gate")

    docs_plan = impact.classify_changes(
        ["README.md"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    ).to_dict()
    docs_eval = gate.evaluate_gate(docs_plan, _results_for_plan(docs_plan))
    assert docs_eval.passed is True
    assert docs_eval.failures == ()
    assert "Eureka Quality Gate: PASS" in docs_eval.to_markdown()

    code_plan = impact.classify_changes(
        ["src/eureka/dare/postgres_execution.py"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    ).to_dict()
    code_eval = gate.evaluate_gate(code_plan, _results_for_plan(code_plan))
    assert code_eval.passed is True
    assert code_eval.failures == ()


@pytest.mark.parametrize("bad_conclusion", ["skipped", "cancelled", "timed_out", "failure"])
def test_quality_gate_fails_when_required_job_does_not_succeed(bad_conclusion: str) -> None:
    impact = _load("change_impact")
    gate = _load("quality_gate")
    plan = impact.classify_changes(
        ["apps/web/app/workbench.tsx"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    ).to_dict()
    results = _results_for_plan(plan)
    for row in results:
        if row["job"] == "l2-system-acceptance":
            row["conclusion"] = bad_conclusion
    evaluation = gate.evaluate_gate(plan, results)
    assert evaluation.passed is False
    assert any("l2-system-acceptance" in msg for msg in evaluation.failures)


def test_quality_gate_fails_on_missing_job_sha_mismatch_unexpected_skip_and_head_only() -> None:
    impact = _load("change_impact")
    gate = _load("quality_gate")
    plan = impact.classify_changes(
        ["README.md"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    ).to_dict()

    # Missing required job
    missing_results = [r for r in _results_for_plan(plan) if r["job"] != "l0-contracts"]
    missing_eval = gate.evaluate_gate(plan, missing_results)
    assert missing_eval.passed is False
    assert any("missing result" in msg for msg in missing_eval.failures)

    # Candidate SHA mismatch
    mismatch_results = _results_for_plan(plan)
    mismatch_results[0]["tested_candidate_sha"] = HEAD_SHA
    mismatch_eval = gate.evaluate_gate(plan, mismatch_results)
    assert mismatch_eval.passed is False
    assert any("tested_candidate_sha mismatch" in msg for msg in mismatch_eval.failures)

    # Unexpected skipped on NOT_APPLICABLE job (must be explicit not_applicable with reason)
    skipped_results = _results_for_plan(plan)
    for row in skipped_results:
        if row["job"] == "l2-system-acceptance":
            row["conclusion"] = "skipped"
    skipped_eval = gate.evaluate_gate(plan, skipped_results)
    assert skipped_eval.passed is False
    assert any("unexpected conclusion 'skipped'" in msg for msg in skipped_eval.failures)

    # Head-only PR run cannot pass merge-candidate gate by default
    head_only_plan = impact.classify_changes(
        ["README.md"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=HEAD_SHA,
        head_only=True,
    ).to_dict()
    head_only_eval = gate.evaluate_gate(head_only_plan, _results_for_plan(head_only_plan))
    assert head_only_eval.passed is False
    assert any("head-only" in msg for msg in head_only_eval.failures)


@pytest.mark.parametrize("defect", ["missing", "duplicate", "unknown", "level", "event"])
def test_gate_rejects_incomplete_or_inconsistent_registry(defect: str) -> None:
    plan = (
        _load("change_impact")
        .classify_changes(
            ["README.md"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=CANDIDATE_SHA,
        )
        .to_dict()
    )
    if defect == "missing":
        plan["jobs"] = plan["jobs"][:1]
    elif defect == "duplicate":
        plan["jobs"].append(plan["jobs"][0])
    elif defect == "unknown":
        plan["jobs"][0]["job"] = "unknown"
    elif defect == "level":
        plan["jobs"][0]["level"] = "L4"
    results = _results_for_plan(plan)
    if defect == "event":
        results[0]["event_name"] = "workflow_dispatch"
    assert not _load("quality_gate").evaluate_gate(plan, results).passed


def test_source_checkout_cannot_masquerade_as_merge_candidate() -> None:
    plan = (
        _load("change_impact")
        .classify_changes(
            ["README.md"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=HEAD_SHA,
        )
        .to_dict()
    )
    gate = _load("quality_gate")
    assert plan["head_only"] is True
    assert not gate.evaluate_gate(plan, _results_for_plan(plan)).passed
    assert gate.evaluate_gate(plan, _results_for_plan(plan), allow_head_only=True).passed
    plan["head_only"] = False
    assert not gate.evaluate_gate(plan, _results_for_plan(plan), allow_head_only=True).passed


def test_actions_cancelled_or_unexpected_skip_fails_even_with_matching_receipts() -> None:
    plan = (
        _load("change_impact")
        .classify_changes(
            ["README.md"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=CANDIDATE_SHA,
        )
        .to_dict()
    )
    gate = _load("quality_gate")
    needs = {
        name: {"result": "success"} for name in ("plan", "contracts", "python", "web", "compose")
    }
    for name in ("components", "python", "web"):
        needs[name] = {"result": "skipped"}
    receipts = _results_for_plan(plan)
    assert gate.evaluate_gate(plan, receipts, actions_needs=needs).passed
    for job in ("python", "web"):
        for bad in ("cancelled", "failure", "success"):
            needs[job]["result"] = bad
            assert not gate.evaluate_gate(plan, receipts, actions_needs=needs).passed
        needs[job]["result"] = "skipped"
    for bad in ("skipped", "cancelled", "timed_out", "failure"):
        needs["compose"]["result"] = bad
        assert not gate.evaluate_gate(plan, receipts, actions_needs=needs).passed
    del needs["compose"]
    assert not gate.evaluate_gate(plan, receipts, actions_needs=needs).passed
