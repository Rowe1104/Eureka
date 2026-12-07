"""Exercise the science selection and verified pass receipts used by L2."""

import importlib
import json
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"


@pytest.mark.parametrize(
    ("paths", "release", "expected"),
    [
        (["apps/web/app/workspace.css"], False, set()),
        (["tools/check_visibility_compose.sh"], False, {"visibility"}),
        (["tools/check_method_pilot.py", "apps/web/app/workspace.css"], False, {"method"}),
        (["tools/check_private.py"], False, {"study", "method"}),
        (["src/eureka/private_study.py"], False, {"study", "visibility", "method"}),
        (
            ["tools/check_study_compose.sh", "tools/check_method_pilot.py"],
            False,
            {"method", "study"},
        ),
        (["apps/web/app/workspace/route.ts"], False, {"study", "visibility", "method"}),
        (["unmapped.txt"], False, {"study", "visibility", "method"}),
        (["apps/web/app/workspace.css"], True, {"study", "visibility", "method"}),
    ],
)
def test_scenario_selection(
    monkeypatch: pytest.MonkeyPatch, paths: list[str], release: bool, expected: set[str]
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    impact = importlib.import_module("compose_impact")
    selection = impact.select_science(
        {"changed_files": paths, "fail_closed_reason": None}, release=release
    )
    assert {name for name, row in selection["scenarios"].items() if row["selected"]} == expected
    assert all(row["reason"] for row in selection["scenarios"].values())
    if paths == ["src/eureka/private_study.py"]:
        assert selection["full_reason"]


def test_credit_requires_same_candidate_success_and_known_component_semantics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    coverage = importlib.import_module("compose_coverage")
    ids = dict(
        event_name="pull_request",
        source_head_sha="head",
        base_sha="base",
        tested_candidate_sha="merge",
    )
    group = "l1-web-workspace"
    plan = dict(
        **ids, compose={"full_reason": None}, jobs=[{"job": group, "requirement": "REQUIRED"}]
    )
    directory = tmp_path / f"diagnostics-{group}-merge-1"
    suite = directory / "suite"
    suite.mkdir(parents=True)
    (suite / "shard.xml").write_text(
        '<testsuite><testcase classname="tests.integration.test_web_workspace" name="test_research_workspace"/><testcase classname="tests.integration.test_web_workspace" name="test_governance_workspace"><skipped/></testcase><testcase classname="tests.integration.test_compose" name="test_postgres_persistence"/></testsuite>'
    )
    assert coverage.covered_cases(plan, tmp_path) == {}
    receipt = directory / f"{group}.json"
    receipt.write_text(json.dumps(dict(**ids, job=group, conclusion="success")))
    assert coverage.covered_cases(plan, tmp_path) == {
        "tests/integration/test_web_workspace.py::test_research_workspace": group
    }
    assert coverage.covered_cases(plan | {"compose": {"full_reason": "release"}}, tmp_path) == {}
    receipt.write_text(
        json.dumps(ids | {"job": group, "conclusion": "success", "source_head_sha": "old"})
    )
    with pytest.raises(ValueError, match="Mismatched"):
        coverage.covered_cases(plan, tmp_path)
    stage = importlib.import_module("ci_stage")
    output = tmp_path / "negative" / "compose-inputs.json"
    with pytest.raises(ValueError, match="Mismatched"):
        stage.write_compose_inputs(plan, tmp_path, output, ids)
    assert json.loads(output.read_text()) == dict(
        **ids, passed=False, reason="component_coverage_unverified", error_type="ValueError"
    )
