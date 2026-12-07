"""Unit and fail-closed tests for the WP-00 change-impact classifier."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"
MODULE_PATH = TOOLS_DIR / "change_impact.py"

BASE_SHA = "42019d9bdfcd296090a11c340976cb42b09ea8ce"
HEAD_SHA = "1111111111111111111111111111111111111111"
CANDIDATE_SHA = "2222222222222222222222222222222222222222"


def _load_module() -> ModuleType:
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("eureka_change_impact", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _job_map(plan: Any) -> dict[str, tuple[str, str]]:
    return {job.job: (job.requirement, job.reason) for job in plan.jobs}


def test_pure_markdown_docs_mark_l1_l2_l3_not_applicable_with_reason() -> None:
    mod = _load_module()
    plan = mod.classify_changes(
        ["README.md", "AGENTS.md", "docs/03-无人值守开发计划.md"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    )
    assert plan.fail_closed is False
    assert plan.source_head_sha == HEAD_SHA
    assert plan.base_sha == BASE_SHA
    assert plan.tested_candidate_sha == CANDIDATE_SHA
    jobs = _job_map(plan)
    assert jobs["l0-contracts"][0] == "REQUIRED"
    assert jobs["l0-python"][0] == "NOT_APPLICABLE"
    assert jobs["l0-web"][0] == "NOT_APPLICABLE"
    for group in mod.L1_COMPONENT_GROUPS:
        req, reason = jobs[f"l1-{group}"]
        assert req == "NOT_APPLICABLE"
        assert reason == "docs_only_change"
    assert jobs["l2-system-acceptance"] == ("NOT_APPLICABLE", "docs_only_change")
    assert jobs["l3-scientific-validation"] == ("NOT_APPLICABLE", "docs_only_change")
    assert jobs["l4-long-running-validation"] == ("NOT_APPLICABLE", "manual_or_scheduled_only")


@pytest.mark.parametrize(
    "contract", ["openapi.yaml", "method-strategy.schema.json", "kernel-state-machines.json"]
)
def test_contracts_and_frozen_protocols_are_never_treated_as_docs_only(contract: str) -> None:
    mod = _load_module()
    oas_plan = mod.classify_changes(
        [f"docs/standards/contracts/{contract}"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    )
    oas_jobs = _job_map(oas_plan)
    assert oas_jobs["l1-kernel-authority"][0] == "REQUIRED"
    assert oas_jobs["l1-agent-execution"][0] == "REQUIRED"
    assert oas_jobs["l1-research-evidence"][0] == "REQUIRED"
    assert oas_jobs["l2-system-acceptance"][0] == "REQUIRED"

    proto_plan = mod.classify_changes(
        ["docs/research-protocols/private-counter-study-v1.json"],
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
    )
    proto_jobs = _job_map(proto_plan)
    assert proto_jobs["l2-system-acceptance"][0] == "REQUIRED"
    assert proto_jobs["l3-scientific-validation"][0] == "REQUIRED"


def test_dare_migrations_research_web_and_tools_trigger_expected_levels() -> None:
    mod = _load_module()

    dare_jobs = _job_map(
        mod.classify_changes(
            ["src/eureka/dare/postgres_execution.py"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=CANDIDATE_SHA,
        )
    )
    for group in mod.L1_COMPONENT_GROUPS:
        assert dare_jobs[f"l1-{group}"][0] == "REQUIRED"
    assert dare_jobs["l2-system-acceptance"][0] == "REQUIRED"

    mig_jobs = _job_map(
        mod.classify_changes(
            ["migrations/versions/m018_executor_controls.py"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=CANDIDATE_SHA,
        )
    )
    assert mig_jobs["l1-storage-migration-recovery"][0] == "REQUIRED"
    assert mig_jobs["l1-kernel-authority"][0] == "REQUIRED"
    assert mig_jobs["l2-system-acceptance"][0] == "REQUIRED"

    research_jobs = _job_map(
        mod.classify_changes(
            ["src/eureka/proposal_quality.py"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=CANDIDATE_SHA,
        )
    )
    assert research_jobs["l1-research-evidence"][0] == "REQUIRED"
    assert research_jobs["l2-system-acceptance"][0] == "REQUIRED"
    assert research_jobs["l3-scientific-validation"][0] == "REQUIRED"

    web_jobs = _job_map(
        mod.classify_changes(
            ["apps/web/app/workbench.tsx"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha=CANDIDATE_SHA,
        )
    )
    assert web_jobs["l1-web-workspace"][0] == "REQUIRED"
    assert web_jobs["l2-system-acceptance"][0] == "REQUIRED"
    assert web_jobs["l1-agent-execution"][0] == "NOT_APPLICABLE"


@pytest.mark.parametrize(
    ("files", "diff_error", "expected_prefix"),
    [
        ([], None, "empty_diff"),
        (["unknown_top_level/file.bin"], None, "unrecognized_paths:"),
        (["README.md"], "git_fetch_failed", "diff_error:"),
    ],
)
def test_classifier_fails_closed_on_empty_unrecognized_or_diff_error(
    files: list[str],
    diff_error: str | None,
    expected_prefix: str,
) -> None:
    mod = _load_module()
    plan = mod.classify_changes(
        files,
        event_name="pull_request",
        source_head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
        tested_candidate_sha=CANDIDATE_SHA,
        diff_error=diff_error,
    )
    assert plan.fail_closed is True
    assert plan.fail_closed_reason is not None
    assert plan.fail_closed_reason.startswith(expected_prefix)
    jobs = _job_map(plan)
    for group in mod.L1_COMPONENT_GROUPS:
        assert jobs[f"l1-{group}"][0] == "REQUIRED"
    assert jobs["l2-system-acceptance"][0] == "REQUIRED"
    assert jobs["l3-scientific-validation"][0] == "REQUIRED"


def test_classifier_rejects_missing_shas() -> None:
    mod = _load_module()
    with pytest.raises(ValueError, match="tested_candidate_sha"):
        mod.classify_changes(
            ["README.md"],
            event_name="pull_request",
            source_head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            tested_candidate_sha="",
        )
