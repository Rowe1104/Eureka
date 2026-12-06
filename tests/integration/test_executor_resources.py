"""M3-09 private authorization, effective admission, and immutable Run settlement."""

import json
from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from sqlalchemy.exc import DBAPIError

from eureka.dare.application import deny
from eureka.dare.domain.authority import CommandContext, Consent, Denial, Rejected, Scope
from eureka.dare.domain.execution import Claim
from eureka.dare.executor_resources import ResourceChange
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import PostgresAuthority
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.executors import stage_result
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.research_reads import ResearchReads

from .authority_support import actor, create, inspect_as_kernel, next_command
from .execution_support import state
from .test_arp import Participant
from .test_arp import anyio_backend as anyio_backend
from .test_arp import participant as participant
from .test_materials import add_input
from .test_offline_model import model_task as model_task
from .test_research_reads import credential
from .test_web_workspace import compose_case


@pytest.mark.anyio
async def test_private_resource_authorization(database: str, participant: Participant) -> None:
    p = participant
    admin, reader = uuid4().hex, uuid4().hex
    agent, _ = await p.join()
    ctx = p.trial.ctx
    scopes = (Scope.READ, Scope.OPERATIONS_READ, Scope.ADMIN)
    read_only = scopes[:2]
    shadow = replace(ctx, actor=actor(database, governance=True), grant=uuid4())
    expiry = credential(shadow, reader, read_only).expires_at
    PostgresAuthority(database).issue_grant(
        next_command(ctx, 0), Consent(shadow.grant, shadow.actor, 1, read_only, expiry)
    )
    case = compose_case(
        database,
        p.host,
        (credential(ctx, admin, scopes), credential(shadow, reader, scopes)),
        {"admin": admin, "reader": reader, "agent": agent},
        {},
    )
    assert (await case.call("admin", "entry"))["can_manage_executors"]
    assert not (await case.call("reader", "entry"))["can_manage_executors"]
    assert (await case.call("agent", "executors", 403))["code"] == "SCOPE_DENIED"
    assert (await case.call("unknown", "executors", 401))["code"] == "INVALID_CREDENTIAL"
    with psycopg.connect(database) as db:
        [(target,)] = db.execute(
            "SELECT id FROM grant_record WHERE project_id=%s AND actor_id=%s",
            (ctx.project, p.host.member.agent),
        ).fetchall()
        # Maximum-length registered unit names can exceed the workspace body limit
        # together. A disable or single-unit change cannot depend on posting them all.
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO executor_limit VALUES (%s,%s,1,%s,%s)",
                [(ctx.project, target, f"{i:03d}" + "x" * 125, 2**63 - 1) for i in range(126)],
            )
    rows = (await case.call("reader", "executors"))["items"]
    row = next(item for item in rows if item["ref"] == str(target))
    assert len(row["unit_limits"]) == 128
    assert len(json.dumps(row["unit_limits"]).encode()) > 16384
    assert row["verified"] and row["authorized"] and row["admission_enabled"]
    assert not {"conditions", "attestation", "token", "provider"} & row.keys()
    disabled = dict(
        ref=str(target),
        consent_version=row["consent_version"],
        version=row["version"],
        key=str(uuid4()),
        disabled=True,
        max_seconds=row["runtime_limit"],
        unit_limits={},
    )
    assert (await case.call("reader", "configure_executor", 403, **disabled))[
        "code"
    ] == "SCOPE_DENIED"
    assert (await case.call("agent", "configure_executor", 403, **disabled))[
        "code"
    ] == "SCOPE_DENIED"
    invalid = {**disabled, "provider_api_key": "synthetic-ignored-field"}
    assert (await case.call("admin", "configure_executor", 400, **invalid))["code"] == "BAD_REQUEST"
    foreign = create(database).ctx
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO executor_profile VALUES (%s,%s,1,'simulated',%s,true,
               ARRAY['observe'],ARRAY['observe'],'{}',60)""",
            (foreign.project, foreign.grant, uuid4()),
        )
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'tasks:work') WHERE id=%s",
            (foreign.grant,),
        )
    assert (
        await case.call(
            "admin", "configure_executor", 404, **{**disabled, "ref": str(foreign.grant)}
        )
    )["code"] == "NOT_FOUND"
    with inspect_as_kernel(database, ctx.project) as db:
        assert {ref for (ref,) in db.execute("SELECT grant_id FROM executor_admission")} == {
            target,
            ctx.grant,
        }

    decision = PostgresDecisions(database)
    decision.decide(next_command(ctx, 0))
    before = await case.call("agent", "tasks")
    [task] = [item for item in before["items"] if item["resources"]["claimable"]]
    assert (await case.call("admin", "configure_executor", **disabled)) == {"version": "1"}
    assert (await case.call("admin", "configure_executor", **disabled)) == {"version": "1"}
    assert (await case.call("admin", "configure_executor", 409, **{**disabled, "disabled": False}))[
        "code"
    ] == "IDEMPOTENCY_MISMATCH"
    rows = (await case.call("reader", "executors"))["items"]
    current = next(item for item in rows if item["ref"] == str(target))
    assert not current["admission_enabled"]
    assert current["unit_limits"] == row["unit_limits"]
    blocked = await case.call("agent", "task", ref=task["task_id"])
    assert not blocked["resources"]["claimable"]
    refused = await p.post(
        f"/v1/tasks/{task['task_id']}/claim",
        agent,
        {"expected_version": task["row_version"], "policy_version": task["policy_version"]},
        uuid4().hex,
    )
    assert refused.status_code == 409
    decision.run_pending(next_command(ctx, 0))
    assert not any(
        row["resources"]["claimable"] for row in (await case.call("agent", "tasks"))["items"]
    )
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM lease").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM reservation").fetchone() == (0,)
        assert db.execute("SELECT version,disabled FROM executor_control").fetchall() == [(1, True)]
    authority = PostgresAuthority(database)
    deny(authority, p.ledger, next_command(ctx, 1), Denial.REVOKE, target)
    rows = (await case.call("reader", "executors"))["items"]
    assert [item["ref"] for item in rows] == [str(ctx.grant)]
    assert (await case.call("admin", "configure_executor", 404, **disabled))["code"] == "NOT_FOUND"
    deny(authority, p.ledger, next_command(ctx, 1), Denial.REVOKE, ctx.grant)
    assert (await case.call("admin", "configure_executor", 403, **disabled))["code"] == "REVOKED"
    assert (await case.call("admin", "executors", 403))["code"] == "REVOKED"


def test_offline_model_limits_and_rollback(
    database: str,
    model_task: tuple[CommandContext, Claim],
    objects: tuple[S3Client, S3Client],
) -> None:
    ctx, claim = model_task
    admin, proxy = objects
    add_input(database, admin, ctx, claim, "public", b"synthetic")
    token = uuid4().hex
    service = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    reads = ResearchReads(
        database, ctx.project, uuid4().hex, (credential(ctx, token, tuple(Scope)),)
    )
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "m017_study_followup")
    assert service.get_task(ctx, claim.task).resources.claimable
    command.upgrade(cfg, "head")
    [baseline] = reads.executor_resources(token)["items"]
    assert baseline["kind"] == "project_model_offline"
    assert baseline["model_limits"] == {
        "input_items": 32,
        "input_utf8_bytes": 4096,
        "response_bytes": 128,
    }
    limits = {unit: int(maximum) for unit, maximum in baseline["unit_limits"].items()}
    original = ResourceChange(ctx.grant, ctx.consent_version, 0, False, 30, limits)
    assert service.get_task(ctx, claim.task).resources.claimable
    for invalid in (
        replace(original, max_seconds=111),
        replace(original, unit_limits={**limits, "action": 101}),
        replace(original, unit_limits={**limits, "unapproved": 1}),
    ):
        with pytest.raises(Rejected, match="invalid_caps"):
            reads.executor_resources(token, key=uuid4(), change=invalid)
    lower = replace(original, unit_limits={"action": 0})
    assert reads.executor_resources(token, key=uuid4(), change=lower) == {"version": "1"}
    assert reads.executor_resources(token)["items"][0]["unit_limits"] == {
        **baseline["unit_limits"],
        "action": "0",
    }
    assert service.get_task(ctx, claim.task).resources.reason_code == "policy_blocked"
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        with pytest.raises(Rejected, match="policy_blocked"):
            service.claim(ctx, claim)
        assert state(db) == before
    with pytest.raises(Rejected, match="version_conflict"):
        reads.executor_resources(token, key=uuid4(), change=original)
    assert reads.executor_resources(token, key=uuid4(), change=replace(original, version=1)) == {
        "version": "2"
    }
    assert service.get_task(ctx, claim.task).resources.max_runtime_seconds == 30
    receipt = service.claim(ctx, claim)
    assert reads.executor_resources(
        token,
        key=uuid4(),
        change=replace(original, version=2, disabled=True, max_seconds=1),
    ) == {"version": "3"}
    assert service.claim(ctx, claim) == receipt
    run = (claim.workflow, claim.task, receipt.attempt)
    ticket = stage_result(service, next_command(ctx, 3), *run)
    service.submit(next_command(ctx, 3), *run, ticket)
    with admin.get_object(Bucket=MATERIALS, Key=f"{ctx.project}/{ticket}")["Body"] as body:
        assert body.read() == b'{"count": 9}'
    with pytest.raises(DBAPIError, match="executor control history exists"):
        command.downgrade(cfg, "m017_study_followup")
    with psycopg.connect(database) as db:
        assert db.execute("SELECT kind,online,max_seconds FROM executor_profile").fetchall() == [
            ("project_model_offline", True, 110)
        ]
        assert db.execute("SELECT version FROM executor_control ORDER BY version").fetchall() == [
            (1,),
            (2,),
            (3,),
        ]
        assert db.execute("SELECT state FROM task").fetchall() == [("SUBMITTED",)]
        assert db.execute(
            "SELECT count(*) FROM budget_account WHERE held<>0 OR unknown_held<>0"
        ).fetchone() == (0,)
