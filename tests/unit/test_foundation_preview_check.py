"""Exercise the acceptance comparator; these responses are synthetic unit-test inputs."""

import importlib
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "cycle",
        "foreign",
        "lost_version",
        "changed_link",
        "duplicate_receipt",
        "stale",
        "became_stale",
    ],
)
def test_foundation_projection_comparison(fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    checker = importlib.import_module("check_foundation_preview")
    item = {"goal_ref": "goal", "title": "Synthetic question", "program_version_ref": "v1"}
    old = {"goal_ref": "legacy", "title": "Previous goal", "program_version_ref": None}
    records: list[dict[str, Any]] = [
        {"version_ref": "v1", "links": [], "source_refs": [{"id": "a"}, {"id": "b"}]},
        {"version_ref": "v2", "links": [{"role": "program", "version_ref": "v1"}]},
    ]
    receipt = {"receipt_ref": "r1", "manifest_version_ref": "v2"}
    expected = {
        "project_id": "p",
        "tested_candidate_sha": "a" * 40,
        "goals": [
            {"item": item, "records": deepcopy(records), "receipts": [receipt]},
            {"item": old, "records": [], "receipts": []},
        ],
    }
    records[0]["source_refs"].reverse()
    if fault == "changed_link":
        records[1]["links"] = [{"role": "program", "version_ref": "other"}]

    entry_reads = 0

    def read(query: dict[str, Any]) -> dict[str, Any]:
        nonlocal entry_reads
        if query == {"view": "entry"}:
            entry_reads += 1
            stale = fault == "stale" or (fault == "became_stale" and entry_reads > 1)
            return {
                "project_id": "p",
                "can_read_goals": True,
                "preview": {
                    "data_type": "synthetic",
                    "work_package": "WP-01",
                    "freshness": "stale" if stale else "current",
                    "tested_candidate_sha": "a" * 40,
                },
            }
        assert query["view"] == "research_foundation"
        page: dict[str, Any] = {"project_id": "p", "next_cursor": None}
        if "ref" not in query:
            if "cursor" not in query:
                return {**page, "next_cursor": "more-goals", "items": [item]}
            assert query["cursor"] == "more-goals"
            return {**page, "items": [old]}
        if query["ref"] == "legacy":
            return {
                **page,
                "goal_ref": "legacy",
                "title": old["title"],
                "records": [],
                "receipts": [],
            }
        assert query["ref"] == "goal"
        page.update(goal_ref="goal", title=item["title"])
        if "cursor" not in query:
            return {**page, "next_cursor": "more-versions", "records": records[:1], "receipts": []}
        assert query["cursor"] == "more-versions"
        return {
            **page,
            "project_id": "foreign" if fault == "foreign" else "p",
            "next_cursor": "more-versions" if fault == "cycle" else None,
            "records": [] if fault == "lost_version" else records[1:],
            "receipts": [receipt] * (2 if fault == "duplicate_receipt" else 1),
        }

    if fault == "none":
        assert checker.reconcile(read, expected) == {
            "tested_candidate_sha": "a" * 40,
            "project_id": "p",
            "goals": 2,
            "versions": 2,
            "receipts": 1,
        }
    else:
        with pytest.raises(ValueError):
            checker.reconcile(read, expected)
