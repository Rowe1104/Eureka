"""Failure modes of the package acceptance comparator with public synthetic records."""

import importlib
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize("fault", ["none", "foreign", "repeated", "missing", "changed"])
def test_discovery_projection_reconciles_every_page(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    checker = importlib.import_module("check_discovery_preview")
    root = {"goal_ref": "goal", "title": "Public paired observations", "program_version_ref": "a"}
    versions = [
        {"version_ref": "a", "payload": {"question": "public"}},
        {"version_ref": "b", "payload": {"actual_cost": None}},
    ]
    export = {"project_id": "p", "goals": [{"item": root, "records": versions, "receipts": []}]}

    def read(query: dict[str, Any]) -> dict[str, Any]:
        assert query["view"] == "research_foundation"
        page = {"project_id": "p", "next_cursor": None}
        if "ref" not in query:
            return {**page, "items": [root]}
        assert query["ref"] == "goal"
        page.update(goal_ref="goal", title=root["title"])
        if "cursor" not in query:
            return {**page, "records": versions[:1], "receipts": [], "next_cursor": "2"}
        assert query["cursor"] == "2"
        return {
            **page,
            "project_id": "x" if fault == "foreign" else "p",
            "records": []
            if fault == "missing"
            else [
                {**versions[1], "payload": {"actual_cost": 0}}
                if fault == "changed"
                else versions[1]
            ],
            "receipts": [],
            "next_cursor": "2" if fault == "repeated" else None,
        }

    if fault == "none":
        assert checker.reconcile(read, export)["detail_pages"] == 2
    else:
        with pytest.raises(ValueError):
            checker.reconcile(read, export)
