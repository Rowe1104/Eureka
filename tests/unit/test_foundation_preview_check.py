"""Exercise the acceptance comparator; these responses are synthetic unit-test inputs."""

import argparse
import importlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4, uuid5

import pytest

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.research_foundation import CodeSnapshot, EvidenceProfile, ResearchDraft
from eureka.private_bootstrap import bootstrap
from eureka.private_study_setup import StudyInput


def test_seed_uses_persisted_claim_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    helper = importlib.import_module("seed_foundation_preview")
    goal, actor, grant = uuid4(), uuid4(), uuid4()
    inputs = helper.Inputs(
        goal,
        uuid4(),
        datetime.now(UTC),
        uuid4(),
        uuid4(),
        CodeSnapshot(
            artifact_ref=uuid4(), object_version="v1", sha256="a" * 64, form="full_source"
        ),
        uuid4(),
        uuid4(),
        "scope returned by the registered claim",
    )
    writer = Mock()
    profiles: list[EvidenceProfile] = []

    def context(label: str, expected: int) -> CommandContext:
        key = uuid5(goal, label)
        return CommandContext(goal, actor, grant, 1, 0, 0, expected, key, key)

    def record(ctx: CommandContext, draft: ResearchDraft) -> UUID:
        if isinstance(draft.payload, EvidenceProfile):
            profiles.append(draft.payload)
        return ctx.command_id

    def freeze(ctx: CommandContext, draft: ResearchDraft) -> UUID:
        if ctx.command_id == context("invalid code digest", 0).command_id:
            raise Rejected("snapshot_digest_mismatch")
        return ctx.command_id

    writer.record_research_version.side_effect = record
    writer.freeze_research_manifest.side_effect = freeze
    writer.append_manifest_receipt.return_value = uuid4()
    helper.seed(writer, context, inputs, lambda: "unit test")
    assert profiles and all(
        p.scope == inputs.claim_scope and p.claim_ref == inputs.claim for p in profiles
    )


def test_private_finding_export_uses_publication_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    helper = importlib.import_module("seed_foundation_preview")
    row = {"kind": "research_finding", "payload": {"publication_ref": None}}
    assert helper.exported_version(row) == {**row, "publication_state": "private"}
    with pytest.raises(ValueError, match="remain private"):
        helper.exported_version(
            {"kind": "research_finding", "payload": {"publication_ref": "release"}}
        )
    assert helper.exported_version({"kind": "program"}) == {"kind": "program"}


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


@pytest.mark.parametrize("fault", ["none", "other_package", "stale", "candidate_changed"])
def test_only_the_verified_wp01_slot_can_seed(
    fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    preview = importlib.import_module("private_preview")
    slot = tmp_path / "slot"
    (slot / "public").mkdir(parents=True)
    (slot / "src/tools").mkdir(parents=True)
    (slot / "src/tools/seed_foundation_preview.py").write_text(
        "# candidate source", encoding="utf8"
    )
    (tmp_path / "state.json").write_text(json.dumps({"active": slot.name}))
    ids = {"source_head_sha": "1" * 40, "base_sha": "2" * 40, "tested_candidate_sha": "3" * 40}
    facts = {
        **ids,
        "source_head_sha": "4" * 40 if fault == "stale" else ids["source_head_sha"],
        "work_package": "WP-00" if fault == "other_package" else "WP-01",
    }
    (slot / "public/build.json").write_text(json.dumps(facts))
    responses = iter([ids, None if fault == "candidate_changed" else ids])
    monkeypatch.setattr(preview, "get_pr", lambda _: next(responses))
    monkeypatch.setattr(preview, "identity", lambda pr: pr)
    monkeypatch.setattr(preview, "set_freshness", lambda *_: None)
    monkeypatch.setattr(preview, "inspect_live", lambda _: {"project": "p"})
    calls = []

    def stack(*args: Any, capture: bool) -> str:
        assert capture
        calls.append(args)
        return json.dumps({"project_id": "p", "tested_candidate_sha": ids["tested_candidate_sha"]})

    monkeypatch.setattr(preview, "stack", stack)
    args = argparse.Namespace(command="seed-foundation", pr=72)
    if fault == "none":
        preview.operate(args, tmp_path)
    else:
        with pytest.raises(ValueError):
            preview.operate(args, tmp_path)
    assert len(calls) == (1 if fault in ("none", "candidate_changed") else 0)
    if calls:
        assert calls[0] == (
            slot,
            "exec",
            "-T",
            "private-workspace",
            "python",
            "-c",
            "# candidate source",
            "p",
            ids["tested_candidate_sha"],
        )


@pytest.mark.parametrize("flag,dbname", [("0", "preview_aabbccddee11"), ("1", "development")])
def test_preview_seed_refuses_an_unselected_database(
    flag: str, dbname: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EUREKA_PRIVATE_PREVIEW", flag)
    monkeypatch.setenv("POSTGRES_DB", dbname)
    observation = StudyInput(
        previous=1,
        current=2,
        previous_score=1,
        current_score=2,
        previous_config="synthetic",
        current_config="synthetic",
    )
    with pytest.raises(Rejected, match="synthetic_preview_required"):
        bootstrap(study=observation, wp01_preview=True)
