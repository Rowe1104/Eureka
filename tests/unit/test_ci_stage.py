"""CI job receipts, planning and safe export regression tests."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"
STRICT_LANES = [
    "stack",
    "write-1",
    "write-2",
    "write-3",
    "science-normal",
    "science-method",
    "science-missing",
    "science-timeout",
]

# Exact path set of PR #66, whose original run started both full Compose lanes.
DOCS_66 = [
    "docs/04-证据与历史索引.md",
    "docs/wp00-acceptance.md",
    "docs/evidence/wp00/preview-7b17805b.png",
    "docs/evidence/wp00/preview-8ba0f9ab.png",
    "docs/evidence/wp00/preview-941c059b-current.png",
    "docs/evidence/wp00/preview-941c059b-stale.png",
]


@pytest.mark.parametrize(
    ("paths", "static", "python", "web", "lanes"),
    [
        (DOCS_66, True, False, False, []),
        (["docs/standards/contracts/README.md"], True, False, False, []),
        (["docs/standards/15-开发任务计划.md"], False, False, False, []),
        (["apps/web/tests/web.test.mjs"], False, False, True, []),
        (["apps/web/app/presentation.tsx"], False, False, True, ["web-smoke"]),
        (
            DOCS_66 + ["apps/web/app/workspace.css", "tests/unit/test_budget.py"],
            False,
            True,
            True,
            ["web-smoke"],
        ),
        (
            ["apps/web/app/observatory.css", "migrations/env.py"],
            False,
            True,
            True,
            STRICT_LANES,
        ),
        (["src/eureka/governance.py"], False, True, True, STRICT_LANES),
        ([".github/workflows/quality.yml"], False, True, True, STRICT_LANES),
        (["unknown.file"], False, True, True, STRICT_LANES),
        (["tools/check_method_pilot.py"], False, True, True, ["phases", "science"]),
    ],
)
def test_plan_outputs_match_applicable_executors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    paths: list[str],
    static: bool,
    python: bool,
    web: bool,
    lanes: list[str],
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    stage = importlib.import_module("ci_stage")
    monkeypatch.setattr(
        stage,
        "identity",
        lambda: dict(
            event_name="pull_request",
            source_head_sha="head",
            base_sha="base",
            tested_candidate_sha="merge",
        ),
    )
    monkeypatch.setattr(stage, "git_changed_files", lambda *_: paths)
    output = tmp_path / "outputs"
    stage.plan_candidate(tmp_path / "plan", output, False)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert json.loads(values["static_only"]) is static
    assert json.loads(values["run_python"]) is python
    assert json.loads(values["run_web"]) is web
    assert json.loads(values["na_checks"]) == [
        name for name, applicable in (("S0 Python", python), ("S0 Web", web)) if not applicable
    ]
    assert json.loads(values["compose_lanes"]) == lanes
    assert json.loads(values["distributed_write"]) is (lanes == STRICT_LANES)
    if paths == DOCS_66:
        assert values["doc_image"] == "true"
        assert values["run_components"] == values["run_l2"] == "false"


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


def test_doc_links_require_referenced_files_in_both_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    check = importlib.import_module("check_doc_links").check_doc_links
    checkout, image = tmp_path / "checkout", tmp_path / "image"
    for root in (checkout, image):
        (root / "docs").mkdir(parents=True)
        (root / "AGENTS.md").touch()
        (root / "README.md").write_text("[page](docs/page.md)")
        (root / "docs/page.md").write_text("![preview](screen.png)")
        (root / "docs/screen.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    assert check(checkout, image) == 2
    (image / "docs/screen.png").write_bytes(b"")
    with pytest.raises(ValueError, match="Invalid PNG"):
        check(checkout, image)
    (image / "docs/screen.png").unlink()
    with pytest.raises(ValueError, match="Missing"):
        check(checkout, image)


@pytest.mark.parametrize("lanes", [["science", "phases"], ["all"], ["web-smoke"], ["phases"]])
def test_compose_join_requires_each_lane_on_same_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lanes: list[str]
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    stage = importlib.import_module("ci_stage")
    ids = dict(
        event_name="pull_request",
        tested_candidate_sha="merge",
        source_head_sha="head",
        base_sha="base",
    )
    monkeypatch.setenv("PLAN_RESULT", "success")
    monkeypatch.setenv("DOC_IMAGE", "false")
    monkeypatch.setenv("PARTS_RESULT", "success")
    monkeypatch.setenv("COMPONENTS_RESULT", "success")
    monkeypatch.setenv("RUN_COMPONENTS", "true")
    monkeypatch.setenv("RUN_L2", "true")
    monkeypatch.setenv("COMPOSE_LANES", json.dumps(lanes))
    for lane in lanes:
        with pytest.raises(ValueError, match="Missing"):
            stage.verify_compose(tmp_path, ids)
        (tmp_path / f"{lane}.json").write_text(
            json.dumps(dict(job=lane, conclusion="success", **ids))
        )
    stage.verify_compose(tmp_path, ids)
    for result in ("failure", "cancelled", "skipped"):
        monkeypatch.setenv("COMPONENTS_RESULT", result)
        with pytest.raises(ValueError, match="planned components"):
            stage.verify_compose(tmp_path, ids)
    monkeypatch.setenv("COMPONENTS_RESULT", "success")
    with pytest.raises(ValueError, match="receipt"):
        stage.verify_compose(tmp_path, ids | {"tested_candidate_sha": "other"})
    for result in ("failure", "cancelled", "skipped"):
        monkeypatch.setenv("PARTS_RESULT", result)
        with pytest.raises(ValueError, match="Missing"):
            stage.verify_compose(tmp_path, ids)
    monkeypatch.setenv("RUN_L2", "false")
    stage.verify_compose(tmp_path, ids)
    monkeypatch.setenv("DOC_IMAGE", "true")
    for result in ("failure", "cancelled", "skipped"):
        monkeypatch.setenv("VALIDATE_RESULT", result)
        with pytest.raises(ValueError, match="image path"):
            stage.verify_compose(tmp_path, ids)
    monkeypatch.setenv("VALIDATE_RESULT", "success")
    stage.verify_compose(tmp_path, ids)
    monkeypatch.setenv("PLAN_RESULT", "failure")
    with pytest.raises(ValueError, match="plan"):
        stage.verify_compose(tmp_path, ids)


@pytest.mark.parametrize("fault", ["none", "missing", "duplicate", "credit", "skipped", "digest"])
def test_strict_write_join_checks_full_collection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    lanes = importlib.import_module("compose_lanes")
    stage = importlib.import_module("ci_stage")
    regular = tuple(f"case-{i}" for i in range(10))
    heavy = ("restore",)
    digest = lanes.collection_digest(("stack-case", *regular, *heavy))
    out = tmp_path / "write"
    out.mkdir()
    for lane in lanes.WRITE_LANES:
        nodes = lanes.assigned_isolated(regular, heavy, lane)
        if lane == "stack":
            assert not nodes
            nodes = ("stack-case",)
        assert ("restore" in nodes) == (lane == "write-3")
        outcomes = dict.fromkeys(nodes, "passed")
        row = dict(
            phase="write",
            write_lane=lane,
            credited={},
            integrity_errors=[],
            node_outcomes=outcomes,
            collection_sha256=digest,
        )
        if lane == "write-1":
            if fault == "missing":
                outcomes.pop(nodes[0])
            elif fault == "duplicate":
                outcomes["stack-case"] = "passed"
            elif fault == "credit":
                row["credited"] = {nodes[0]: "l1"}
            elif fault == "skipped":
                outcomes[nodes[0]] = "skipped"
            elif fault == "digest":
                row["collection_sha256"] = "different"
        row.update(collected=len(outcomes), executed=len(outcomes))
        (out / f"{lane}.json").write_text(json.dumps(row))
    if fault == "none":
        stage.verify_write_partition(tmp_path)
    else:
        with pytest.raises(ValueError, match="write"):
            stage.verify_write_partition(tmp_path)


def test_junit_export_drops_captured_material_and_preserves_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(TOOLS))
    runner = importlib.import_module("run_integration")
    source = tmp_path / "raw.xml"
    target = tmp_path / "safe.xml"
    source.write_text(
        '<testsuites><testsuite tests="1"><testcase classname="test_ci" name="failure">'
        '<properties><property name="create_db_s" value="0.125000"/>'
        '<property name="test_call_s" value="SECRET"/>'
        '<property name="unrelated" value="0.125000"/></properties>'
        '<failure message="SECRET">SECRET</failure><system-out>SECRET</system-out>'
        "</testcase></testsuite></testsuites>"
    )
    runner.export_junit(source, target)
    result = target.read_text()
    assert "SECRET" not in result
    assert "system-out" not in result
    assert 'classname="test_ci"' in result
    assert "<failure" in result
    assert 'name="create_db_s" value="0.125000"' in result
    assert "test_call_s" not in result
    assert "unrelated" not in result
