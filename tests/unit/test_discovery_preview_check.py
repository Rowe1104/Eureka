"""Failure modes of the package acceptance comparator with public synthetic records."""

import importlib
import json
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize(
    "fault", ["none", "stale", "different-port", "different-image", "different-label"]
)
def test_discovery_operator_binding(
    fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    checker = importlib.import_module("check_discovery_preview")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ids = {
        key: char * 40
        for key, char in (
            ("base_sha", "1"),
            ("source_head_sha", "2"),
            ("tested_candidate_sha", "3"),
        )
    }
    root = tmp_path / ".local/state/eureka/preview/75"
    slot = root / "candidate"
    (slot / "public").mkdir(parents=True)
    (root / "state.json").write_text(json.dumps({"active": slot.name}))
    (slot / "public/build.json").write_text(
        json.dumps(
            {
                **ids,
                "freshness": "stale" if fault == "stale" else "current",
                "work_package": "WP-02",
                "data_type": "synthetic",
                "runtime_image": "runtime",
                "web_image": "web",
            }
        )
    )
    monkeypatch.setattr(checker, "get_pr", lambda _: ids)
    monkeypatch.setattr(checker, "identity", lambda value: value)

    def stack(slot_path: Path, command: str, *args: str, capture: bool) -> str:
        assert slot_path == slot and capture
        if command == "port":
            return "127.0.0.1:19583" if fault == "different-port" else "127.0.0.1:19582"
        return args[-1]

    def docker(*args: str, capture: bool) -> str:
        assert capture
        if args[-2] == "{{.Image}}":
            return (
                "other" if fault == "different-image" else "web" if args[-1] == "web" else "runtime"
            )
        return json.dumps(
            {"eureka." + k: ("other" if fault == "different-label" else v) for k, v in ids.items()}
        )

    monkeypatch.setattr(checker, "stack", stack)
    monkeypatch.setattr(checker, "run", docker)
    if fault == "none":
        assert checker.operator_binding(75, 19582, ids["tested_candidate_sha"])["slot"] == slot.name
    else:
        with pytest.raises(ValueError):
            checker.operator_binding(75, 19582, ids["tested_candidate_sha"])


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
