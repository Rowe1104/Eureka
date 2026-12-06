"""Read M2's real persisted study through the normal Studio origin."""

import json
import sys
from os import environ
from uuid import uuid4

from check_private import request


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
    for route in ("/explore", "/discoveries", "/research"):
        public = request(origin + route)
        assert b"Public research data is not connected" in public and ref.encode() not in public
        assert all(item["revision_ref"].encode() not in public for item in knowledge)
    private_entry = request(origin + "/studio/knowledge")
    assert all(item["revision_ref"].encode() not in private_entry for item in knowledge)
    print(
        f"M3 Studio normal project={project} pages={len(rows)}/{first['total']} "
        f"selected={len(selected)} judgment={ref} review={review['review_ref']} "
        "independent_units=1 action=2 world_tick=2 public_empty=true"
    )


if __name__ == "__main__":
    main(sys.argv[1])
