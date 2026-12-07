"""WP-02 integration drill on a disposable two-project database and versioned object store."""

import hashlib
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client

from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import Program, ResearchDraft
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest
from eureka.hypothesis_engine import Condition
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.research_reads import ResearchReads
from tests.integration.authority_support import next_command
from tests.integration.test_research import setup_case
from tests.integration.test_research_reads import credential


@pytest.mark.parametrize("database", ["m019_research_foundation"], indirect=True)
def test_discovery_round_trip_and_project_isolation(
    database: str, objects: tuple[S3Client, S3Client]
) -> None:
    admin, proxy = objects
    # The first two rows fit both axes. The third challenges the first proposed axis.
    raw = (
        b'{"schema_version":"wp02.observations.v1","outcome":"value","rows":['
        b'{"features":{"a":0,"x":0},"value":0},{"features":{"a":1,"x":1},"value":1},'
        b'{"features":{"a":8,"x":2},"value":2}]}'
    )
    digest = hashlib.sha256(raw).hexdigest()
    pins = {}

    def put(project: UUID, ref: UUID) -> tuple[str, str, int]:
        key = f"{project}/{ref}"
        version = admin.put_object(
            Bucket=MATERIALS, Key=key, Body=raw, ContentType="application/json"
        )["VersionId"]
        pins[key] = version
        return version, digest, len(raw)

    cases = [setup_case(database, public_object=put) for _ in range(2)]
    store = MaterialStore(proxy, QUARANTINE, MATERIALS)
    for case in cases:
        PostgresResearch(database).create_goal(next_command(case.ctx, 0), case.goal)
        PostgresResearchFoundation(database, store).record_research_version(
            next_command(case.ctx, 0),
            ResearchDraft(
                goal_ref=case.goal.id,
                record_id=case.goal.id,
                source_refs=(case.source,),
                payload=Program(scope="public calibration", category="primary", account_refs=()),
            ),
        )

    def inventory() -> tuple[list, list]:
        with psycopg.connect(database) as db:
            return (
                db.execute(
                    "SELECT to_jsonb(v) FROM research_version v ORDER BY version_ref"
                ).fetchall(),
                db.execute(
                    "SELECT to_jsonb(c) FROM research_command c ORDER BY command_id"
                ).fetchall(),
            )

    cfg = Config("alembic.ini")
    old = inventory()
    command.upgrade(cfg, "m020_discovery_sources")
    assert inventory() == old
    host = DiscoveryHost(database, store)
    successful = []
    for case, foreign in (cases, cases[::-1]):
        spec = DiscoveryRequest(
            goal=case.goal.id,
            sources=(case.source,),
            method_ref=case.method,
            conditions=(Condition(id="q", features={"a": 1, "x": 3}),),
        )
        first = next_command(case.ctx, 0)
        manifest = host.run(first, spec)
        successful.append((first, spec, manifest))
        for _ in range(5):
            host.run(next_command(case.ctx, 0), spec)
        token = uuid4().hex
        reads = ResearchReads(
            database,
            case.ctx.project,
            uuid4().hex,
            (credential(case.ctx, token, (Scope.RESEARCH_READ,)),),
        )
        heads = reads.research_foundation(token, "", None)["items"]
        assert [i["goal_ref"] for i in heads] == [str(case.goal.id)]
        page = reads.research_foundation(token, "", case.goal.id)
        assert page["next_cursor"]
        visible = list(page["records"])
        cursors = set()
        while cursor := page["next_cursor"]:
            assert cursor not in cursors
            cursors.add(cursor)
            page = reads.research_foundation(token, cursor, case.goal.id)
            visible.extend(page["records"])
        expected = {
            str(row["version_ref"])
            for (row,) in inventory()[0]
            if row["project_id"] == str(case.ctx.project)
        }
        revisions = sorted(
            (
                r
                for r in visible
                if r["kind"] == "mechanism_hypothesis"
                and {"role": "context_manifest", "version_ref": str(manifest)} in r["links"]
            ),
            key=lambda r: r["revision"],
        )
        old_hyp, revised = revisions
        assert old_hyp["record_id"] == revised["record_id"]
        assert (old_hyp["revision"], revised["revision"]) == (1, 2)
        assert old_hyp["payload"]["forecast"]["predictions"] == {"q": 1}
        assert revised["payload"]["forecast"]["predictions"] == {"q": 3}
        for version, verdict in ((old_hyp, "revise"), (revised, "retain")):
            assert version["source_refs"][0]["sha256"] == digest
            (audit,) = [
                r
                for r in visible
                if r["kind"] == "hypothesis_review"
                and r["payload"]["reviewer"] == "independent-contrast-audit@1"
                and {"role": "mechanism_hypothesis", "version_ref": version["version_ref"]}
                in r["links"]
            ]
            assert audit["payload"]["disposition"] == verdict and audit["payload"]["reason"]
        assert len(visible) == len(expected) and {r["version_ref"] for r in visible} == expected
        before = inventory()
        with pytest.raises(Rejected):
            reads.research_foundation(token, "", foreign.goal.id)
        with pytest.raises(Rejected):
            host.run(
                next_command(case.ctx, 0), spec.model_copy(update={"sources": (foreign.source,)})
            )
        with pytest.raises(Rejected):
            host.run(next_command(case.ctx, 0), spec.model_copy(update={"goal": foreign.goal.id}))
        assert inventory() == before
    persisted = inventory()
    command.downgrade(cfg, "m019_research_foundation")
    assert inventory() == persisted
    command.upgrade(cfg, "m020_discovery_sources")
    for ctx, request, manifest in successful:
        assert host.run(ctx, request) == manifest
    assert inventory() == persisted
    for key, version in pins.items():
        obj = admin.get_object(Bucket=MATERIALS, Key=key, VersionId=version)
        with obj["Body"] as body:
            assert obj["VersionId"] == version and body.read() == raw
