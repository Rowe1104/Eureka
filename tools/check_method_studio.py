"""Check the private Studio wire response against the synthetic M6-05 PG/S3 evidence."""

import json
import sys
from os import environ


def prepare_strategies() -> None:
    from eureka.dare.domain.authority import Scope
    from eureka.dare.postgres_strategies import PostgresStrategies
    from eureka.private_runtime import Deployment

    deployment = Deployment.load()
    c = deployment.config
    service = PostgresStrategies(deployment.connections.pg)
    with service._authorized(c.context("manager"), Scope.READ) as (db, project, _):
        (baseline,) = db.execute(
            "SELECT id FROM active_decision_policy WHERE project_id=%s AND policy_id=%s",
            (c.ref("project"), project.policy_id),
        ).fetchall()[0]
    candidate = service.propose(c.context("researcher", "studio plan"), "cost-aware@1")
    evaluation = service.evaluate(c.context("researcher", "studio evaluation"), candidate)
    review = service.review(c.context("validator", "studio review"), candidate, "pass")
    activation = service.activate(
        c.context("manager", "studio activate"), candidate, "Passed paired comparison"
    )
    rollback = service.activate(
        c.context("manager", "studio rollback", 1), baseline, "Controlled return to baseline"
    )
    print(
        json.dumps(
            dict(
                candidate=candidate,
                baseline=baseline,
                evaluation=evaluation,
                review=review,
                activation=activation,
                rollback=rollback,
            ),
            default=str,
        )
    )


def revoke_staff() -> None:
    from eureka.dare.domain.authority import Denial
    from eureka.dare.postgres import PostgresAuthority
    from eureka.private_runtime import Deployment

    deployment = Deployment.load()
    c = deployment.config
    service = PostgresAuthority(deployment.connections.pg)
    fact = service.begin_denial(
        c.context("manager", "studio revoke reader", 1), Denial.REVOKE, c.context("staff").grant
    )
    service.confirm_denial(fact, deployment.ledger.append_and_verify(fact))


def check_wire(evidence: dict, strategy: dict, *, revoked: bool) -> None:
    from check_private import request

    web = environ["EUREKA_WEB_ORIGIN"]
    bearer = sys.stdin.readline().strip()
    assert bearer

    def call(view: str, status: int = 200, **fields: str) -> dict:
        return json.loads(
            request(
                web + "/workspace",
                token=bearer,
                origin=web,
                code=status,
                payload={"view": view, **fields},
            )
        )

    version = evidence["versions"][0]
    if revoked:
        assert call("entry", 403)["code"] == "REVOKED"
        assert call("methods", 403)["code"] == "REVOKED"
        assert call("methods", 403, kind="method_candidate", ref=version)["code"] == "REVOKED"
        print("M3-06 PASS durable reader revocation: entry, catalog and exact version refused")
        return

    entry = call("entry")
    assert entry["can_read_methods"] and entry["can_review"]
    assert call("timeline")["items"] and call("decisions")["items"]
    catalog = call("methods")
    assert catalog["project_id"] == entry["project_id"]
    items = {(row["kind"], row["version_ref"]): row["state"] for row in catalog["items"]}
    assert {kind for kind, _ in items} == {
        "research_protocol",
        "confirmation_protocol",
        "configured_method",
        "method_candidate",
        "strategy",
    }
    assert items["method_candidate", version] == "REVOKED"
    for i, ref in enumerate(evidence["versions"]):
        detail = call("methods", kind="method_candidate", ref=ref)
        assert detail["history"][-1]["state"] == detail["state"]
        assert [row["state"] for row in detail["history"]] == evidence["states"][i]
        oracle = [row for row in evidence["approvals"] if row[0] == ref]
        assert [(r["ordinal"], r["actor_ref"], r["event_ref"]) for r in detail["history"]] == [
            (r[1], r[2], r[5]) for r in oracle
        ]
        assert all(
            r["approval_ref"] == (o[4] if r["state"] in ("PILOT_APPROVED", "REVOKED") else None)
            for r, o in zip(detail["history"], oracle, strict=True)
        )
        assert detail["source_versions"] == evidence["gap"]["source_versions"]
        if i == 0:
            assert detail["sha256"] == evidence["spec"]["spec_sha256"]
            assert {r["run_ref"]: r["stage"] for r in detail["trials"]} == {
                r["run"]: r["stage"] for r in evidence["results"]
            }
            assert all(r["result_recorded"] and r["validation_passed"] for r in detail["trials"])
            assert {r["visibility"] for r in detail["source_versions"]} == {"public"}
            for source in detail["source_versions"]:
                record = call("record", ref=source["id"])
                assert (record["version"], record["sha256"]) == (
                    source["version"],
                    source["sha256"],
                )
    detail = call("methods", kind="strategy", ref=strategy["candidate"])
    assert detail["state"] == "historical" and detail["baseline_ref"] == strategy["baseline"]
    assert [h["event_ref"] for h in detail["history"]] == [
        strategy["activation"],
        strategy["rollback"],
    ]
    assert detail["history"][0]["independent_review_ref"] == strategy["review"]
    (trial,) = detail["trials"]
    assert trial["evaluation_ref"] == strategy["evaluation"] and trial["assessment"] == "pass"
    assert len(trial["comparison"]) == 6 and len({r["split"] for r in trial["comparison"]}) == 2
    assert call("methods", kind="strategy", ref=strategy["baseline"])["state"] == "active"
    assert items["strategy", strategy["baseline"]] == "active"
    assert {"cases", "seed", "outcomes", "selected"}.isdisjoint(json.dumps(trial).split('"'))
    protocol = next(ref for kind, ref in items if kind == "confirmation_protocol")
    protocol_version = call("methods", kind="confirmation_protocol", ref=protocol)
    assert protocol_version["trials"] == []
    assert (
        protocol_version["label"] == protocol_version["protocol_ref"] == "private-paired-counter@1"
    )
    assert version.encode() not in request(web + "/methods")
    assert version.encode() not in request(web + "/studio/methods")
    print(
        f"M3-06 PASS project={entry['project_id']} protocol={protocol} method={version} "
        f"strategy={strategy['candidate']} comparison={strategy['evaluation']} "
        f"review={strategy['review']} activation={strategy['activation']} rollback={strategy['rollback']}"
    )


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "prepare":
        prepare_strategies()
    elif mode == "revoke":
        revoke_staff()
    else:
        assert mode in ("verify", "verify-revoked")
        check_wire(
            json.loads(sys.argv[2]), json.loads(sys.argv[3]), revoked=mode == "verify-revoked"
        )
