"""Read M2's real persisted study through the normal Studio origin."""

import json
import sys
from collections.abc import Callable
from os import environ
from time import monotonic
from uuid import uuid4

from check_private import request


def check_rounds(workspace: Callable[..., dict], project: str, goal: str) -> None:
    started = monotonic()
    # The shell supplies raw rows from the normal study's database.
    persisted = [json.loads(line) for line in sys.stdin if line.strip()]
    rounds = {row["ref"]: row for row in persisted if row["snapshot"].get("candidates")}
    assert len(rounds) >= 3
    page = workspace("decision_rounds")
    assert page["project_id"] == project and page["total"] == len(rounds)
    listing_snapshot = page["snapshot_ref"]
    seen = set()
    selected_types = set()
    blocked = 0
    candidate_count = 0
    while True:
        for summary in page["items"]:
            ref = summary["decision_ref"]
            assert ref not in seen
            seen.add(ref)
            saved = rounds[ref]
            snapshot = saved["snapshot"]
            detail = workspace("decision_rounds", ref=ref)
            assert detail["project_id"] == saved["project"] == project
            assert all(detail[key] == value for key, value in summary.items())
            assert (detail["strategy_ref"], detail["strategy_version"]) == (
                saved["strategy"],
                saved["revision"],
            )
            assert detail["ranker"] == snapshot.get("ranker", "score@1")
            assert detail["cost_unit"] == snapshot["primary_unit"]
            candidates = detail["candidates"]
            frozen = {entry["intent"]: entry for entry in snapshot["candidates"]}
            assert len(candidates) == len(frozen)
            assert {entry["intent_ref"] for entry in candidates} == frozen.keys()
            candidate_count += len(candidates)
            for entry in candidates:
                intent = entry["intent_ref"]
                candidate = frozen[intent]
                choice = saved["result"]["intents"][intent]
                package = candidate["facts"]["package"]
                assert entry["goal_id"] == goal
                assert (entry["question"], entry["task_type"]) == (
                    package["question"],
                    package["task_type"],
                )
                assert (entry["lane"], entry["estimated_cost"]) == (
                    candidate.get("lane"),
                    candidate.get("cost"),
                )
                assert (
                    entry["outcome"],
                    entry["reason"],
                    entry["score"],
                    entry["score_parts"],
                ) == (
                    choice.get("outcome"),
                    choice.get("reason_code"),
                    choice.get("score"),
                    choice.get("score_parts"),
                )
                if entry["outcome"] == "selected":
                    selected_types.add(entry["task_type"])
                else:
                    blocked += 1

            strategy = workspace("methods", kind="strategy", ref=detail["strategy_ref"])
            assert strategy["project_id"] == project and strategy["kind"] == "strategy"
            assert (strategy["version_ref"], strategy["version"], strategy["label"]) == (
                saved["strategy"],
                saved["revision"],
                detail["ranker"],
            )
            returned = workspace("decision_rounds", ref=ref)
            assert {k: v for k, v in returned.items() if k != "as_of"} == {
                k: v for k, v in detail.items() if k != "as_of"
            }
        cursor = page.get("next_cursor")
        if not cursor:
            break
        page = workspace("decision_rounds", cursor=cursor)
        assert page["snapshot_ref"] == listing_snapshot
    assert seen == rounds.keys()
    assert selected_types == {"observe", "rescore", "confirm"} and blocked > 0
    print(
        f"M3-11 frozen round round-trip PASS rounds={len(seen)} candidates={candidate_count} "
        f"elapsed_seconds={monotonic() - started:.3f}"
    )


def main(scenario: str) -> None:
    origin = environ["EUREKA_WEB_ORIGIN"]
    bearer = sys.stdin.readline().strip()
    assert bearer

    def workspace(view: str, status: int = 200, **fields: object) -> dict:
        return json.loads(
            request(
                origin + "/workspace",
                payload={"view": view, **fields},
                token=bearer,
                origin=origin,
                code=status,
            )
        )

    entry = workspace("entry")
    project = entry["project_id"]
    assert entry["can_read_goals"] and entry["can_read_operations"]
    assert entry["can_read_knowledge"]
    assert entry["can_review"] and not entry["can_publish"]
    assert entry["participation_url"] == environ["ARP_ORIGIN"] + "/participate"
    goals = workspace("goals")
    assert goals["project_id"] == project and len(goals["items"]) == 1
    goal = goals["items"][0]
    assert "independent rescoring" in goal["question"]
    decisions = workspace("decisions")
    assert decisions["project_id"] == project
    assert decisions["items"] and all(d["goal_id"] == goal["goal_id"] for d in decisions["items"])

    if scenario == "missing":
        assert any(d["compilation_status"] == "missing_method" for d in decisions["items"])
        assert workspace("knowledge") == {"items": []}
        print("M3 Studio missing method retained")
        return
    if scenario == "budget":
        assert any(
            d["outcome"] == "ineligible" and d["reason"] == "budget" for d in decisions["items"]
        )
        print("M3 Studio budget stop retained")
        return

    selected = [d for d in decisions["items"] if d["outcome"] == "selected"]
    assert {d["task_type"] for d in selected} == {"observe", "rescore", "confirm"}
    assert all(
        d["reason"] == "selected_by_policy" and d["task_state"] == "ACCEPTED" for d in selected
    )
    check_rounds(workspace, project, goal["goal_id"])
    for decision in selected:
        for source in decision["source_versions"]:
            version = workspace("record", ref=source["id"])
            assert (version["ref"], version["version"], version["sha256"]) == (
                source["id"],
                source["version"],
                source["sha256"],
            )
        if decision["task_type"] != "observe":
            assert workspace("record", ref=decision["basis_ref"])["kind"] == "artifact"

    page = workspace("timeline")
    assert page["next_cursor"]
    first = page
    rows = list(page["items"])
    workspace("evidence", 409, cursor=page["next_cursor"])
    while page.get("next_cursor"):
        page = workspace("timeline", cursor=page["next_cursor"])
        assert page["snapshot_ref"] == first["snapshot_ref"]
        rows.extend(page["items"])
    assert len(rows) == len({r["version_ref"] for r in rows}) == first["total"]
    (judgment,) = [r for r in rows if r["assessment"] == "inconclusive"]
    assert (judgment["independent_units"], judgment["cost_units"]) == (1, 2)
    assert judgment["next_question"] and judgment["incomparable_count"] == 0
    assert workspace("record", ref=judgment["version_ref"])["source_refs"]
    knowledge = workspace("knowledge")["items"]
    assert {item["scope"] for item in knowledge} == {
        "private paired counter / counterexample",
        "private paired counter / inconclusive",
    }
    source = selected[0]["source_versions"][0]["id"]
    (claim,) = {item["claim_ref"] for item in knowledge}
    assert workspace("knowledge", source_ref=source)["items"] == knowledge
    assert workspace("knowledge", claim_ref=claim)["items"] == knowledge
    assert workspace("knowledge", claim_ref=claim, source_ref=source)["items"] == knowledge
    for field in ("claim_ref", "source_ref"):
        assert workspace("knowledge", **{field: str(uuid4())}) == {"items": []}
    workspace("knowledge", 400, source_ref="keyword")
    workspace("knowledge", 404, ref=source)
    for item in knowledge:
        exact = workspace("knowledge", ref=item["revision_ref"])
        record = workspace("record", ref=item["revision_ref"])
        assert exact["retracted_at"] is None
        for field in ("summary", "scope", "claim_ref", "first_observed_at"):
            assert exact[field] == item[field]
        assert set(item["source_refs"]) < set(exact["source_refs"])
        assert exact["source_refs"] == record["source_refs"]
        assert (exact["version"], exact["sha256"]) == (record["version"], record["sha256"])
        for ref in exact["source_refs"]:
            evidence = workspace("record", ref=ref)
            assert evidence["ref"] == ref and len(evidence["sha256"]) == 64
        if item["scope"].endswith("inconclusive"):
            assert judgment["version_ref"] in exact["source_refs"]
    print(
        f"M3-05 PASS active exact revisions/source edges, exact filters and empty results {knowledge}"
    )
    protocols = workspace("methods")
    protocol = workspace("methods", kind="confirmation_protocol", ref=judgment["protocol_ref"])
    assert any(
        r["version_ref"] == protocol["version_ref"] and r["kind"] == protocol["kind"]
        for r in protocols["items"]
    )
    assert len(protocol["sha256"]) == 64
    assert protocol["label"] == protocol["protocol_ref"]
    assert judgment["snapshot_ref"] in {trial["snapshot_ref"] for trial in protocol["trials"]}
    assert {"archive", "objects", "key_sha256"}.isdisjoint(protocol)
    workspace("record", 404, ref=str(uuid4()))
    assert workspace("evidence")["items"]
    coverage = workspace("coverage")["items"]
    assert any(c["goal_id"] == goal["goal_id"] and c["due_event"] for c in coverage)
    assert workspace("diagnostics")["items"]
    accounts = {a["unit_ref"]: a for a in workspace("budget")["accounts"]}
    for unit in ("action", "world_tick"):
        account = accounts[unit]
        assert (account["spent"], account["held"], account["unknown_held"]) == (2, 0, 0)
    assert workspace("operations")["projection_ref"].startswith("task-events:")

    ref = judgment["version_ref"]
    preview = workspace("preview", ref=ref)
    body = dict(
        ref=ref,
        projection=preview["public_projection_ref"],
        key=str(uuid4()),
        reason="Isolated synthetic study review",
        decision="reject",
    )
    review = workspace("review", **body)
    assert review["record"]["decision"] == "reject"
    assert workspace("review", **body) == review
    workspace("review", 409, **{**body, "reason": "Different input with original command ID"})
    for route in ("/explore", "/discoveries", "/research", "/studio/knowledge"):
        public = request(origin + route)
        assert b'type="password"' not in public and ref.encode() not in public
        assert all(item["revision_ref"].encode() not in public for item in knowledge)
    shown = json.loads(request(origin + "/display?view=publications&ref=" + ref))
    assert shown["project_ref"] == project
    (item,) = shown["items"]
    assert item["ref"] == ref and item["state"] == "review_rejected" and item["result"] is None
    for record in knowledge:
        path = origin + "/display?view=knowledge&ref=" + record["revision_ref"]
        if record["scope"].endswith("inconclusive"):
            protected = request(path, code=404)
            assert record["summary"].encode() not in protected
            continue
        anonymous = json.loads(request(path))
        (item,) = anonymous["items"]
        assert item["ref"] == record["revision_ref"]
        assert (item["details"]["summary"], item["details"]["scope"]) == (
            record["summary"],
            record["scope"],
        )
        assert "source_refs" not in item["details"]
    print(
        f"M3 Studio normal project={project} pages={len(rows)}/{first['total']} "
        f"selected={len(selected)} judgment={ref} review={review['review_ref']} "
        "independent_units=1 action=2 world_tick=2 anonymous_display=true"
    )


if __name__ == "__main__":
    main(sys.argv[1])
