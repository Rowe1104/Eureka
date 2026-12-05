"""DEV-010. Real claim/submit and object I/O; only upstream authority inputs are fixtures."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo

from eureka.dare.domain.authority import CommandContext, Consent, Denial, Rejected, Scope
from eureka.dare.domain.execution import Claim
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_execution import PostgresExecution
from eureka.executors import stage_result
from eureka.material_buckets import MATERIALS, QUARANTINE

from .authority_support import actor, inspect_as_kernel, next_command, wait_for_block
from .execution_support import stage_ready, state
from .test_materials import add_input


def plan(db: Connection, ctx: CommandContext, claim: Claim) -> None:
    db.execute(
        """INSERT INTO execution_plan SELECT project_id,task_id,intent_ref,cost_cap_ref,'words@1',
           120,90,ARRAY['observe'],ARRAY['observe'],false,
           '{"tool":"fixed"}','{"sample":"training"}' FROM research_permit WHERE id=%s""",
        (claim.permit,),
    )
    db.execute(
        """INSERT INTO plan_bound SELECT %s,%s,unit_ref,maximum,maximum,NULL
        FROM cost_bound b JOIN budget_account a ON (a.project_id,a.id)=(b.project_id,b.account_id)
        JOIN execution_plan p ON (p.project_id,p.cap_id)=(b.project_id,b.cap_id) WHERE p.task_id=%s""",
        (ctx.project, claim.task, claim.task),
    )


def profile(db: Connection, ctx: CommandContext, kind: str) -> None:
    db.execute(
        """INSERT INTO executor_profile VALUES (%s,%s,%s,%s,%s,true,ARRAY['observe'],
                   ARRAY['observe'],'{"tool":"fixed","sample":"fresh"}',110)""",
        (ctx.project, ctx.grant, ctx.consent_version, kind, uuid4()),
    )
    db.execute(
        """INSERT INTO executor_limit SELECT DISTINCT %s,%s,%s,unit_ref,100 FROM budget_account
                  WHERE project_id=%s AND kind='resource'""",
        (ctx.project, ctx.grant, ctx.consent_version, ctx.project),
    )


def offer(db: Connection, ctx: CommandContext, claim: Claim) -> None:
    db.execute(
        "INSERT INTO executor_offer VALUES (%s,%s,%s,%s)",
        (ctx.project, ctx.grant, ctx.consent_version, claim.task),
    )


@pytest.fixture
def matched(database: str, ready: tuple[CommandContext, Claim]) -> tuple[CommandContext, Claim]:
    ctx, claim = ready
    with psycopg.connect(database) as db:
        plan(db, ctx, claim)
        profile(db, ctx, "simulated")
        offer(db, ctx, claim)
    return ctx, claim


@pytest.mark.parametrize("kind", ["simulated", "controlled_program"])
def test_executor_lifecycle(
    database: str,
    matched: tuple[CommandContext, Claim],
    objects: tuple[S3Client, S3Client],
    kind: str,
) -> None:
    admin, proxy = objects
    owner, claim = matched
    service = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    ctx = owner
    source = add_input(database, admin, ctx, claim, "public", b"two words")
    if kind == "controlled_program":
        # An independent project identity remains available after all volunteers disconnect.
        program = actor(database)
        consent = Consent(
            uuid4(), program, 1, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1)
        )
        service.issue_grant(next_command(owner, 0), consent)
        ctx = replace(owner, actor=program, grant=consent.id)
        with psycopg.connect(database) as db:
            db.execute("UPDATE executor_profile SET online=false")
            db.execute(
                "UPDATE execution_plan SET controlled_only=true, permitted=array_append(permitted,'isolated_validation')"
            )
            db.execute(
                """UPDATE grant_record SET scopes=array_append(scopes,'tasks:work'),claim_limit=1 WHERE id=%s""",
                (ctx.grant,),
            )
            db.execute(
                """INSERT INTO grant_material SELECT project_id,%s,consent_version,policy_ref,
                       destination_ref,input_mode,allowed_kinds,max_upload_bytes FROM grant_material WHERE grant_id=%s""",
                (ctx.grant, owner.grant),
            )
            db.execute(
                """INSERT INTO budget_account SELECT project_id,gen_random_uuid(),kind,%s,unit_ref,
                       currency,precision_digits,window_ref,starts_at,ends_at,limit_units,spent,held,unknown_held,version
                       FROM budget_account WHERE kind='actor_slot'""",
                (ctx.actor,),
            )
            profile(db, ctx, kind)
            db.execute(
                """UPDATE executor_profile SET authorized=array_append(authorized,'isolated_validation'),
                       verified=array_append(verified,'isolated_validation') WHERE grant_id=%s""",
                (ctx.grant,),
            )
            offer(db, ctx, claim)
        assert service.get_task(owner, claim.task).resources.reason_code == "capability_unmet"
        with psycopg.connect(database, autocommit=True) as db:
            db.execute("UPDATE executor_profile SET online=false WHERE grant_id=%s", (ctx.grant,))
            waiting = state(db)
            for offline in (owner, ctx):
                assert (
                    service.get_task(offline, claim.task).resources.reason_code
                    == "capability_unmet"
                )
                with pytest.raises(Rejected, match="capability_unmet"):
                    service.claim(offline, claim)
            assert state(db) == waiting
            db.execute("UPDATE executor_profile SET online=true WHERE grant_id=%s", (ctx.grant,))
    assert service.get_task(ctx, claim.task).resources.claimable
    receipt = service.claim(ctx, claim)
    work = next_command(ctx, 3)
    args = (claim.workflow, claim.task, receipt.attempt)
    ticket = stage_result(service, work, *args)
    assert stage_result(service, work, *args) == ticket
    submit = next_command(ctx, 3)
    event = service.submit(submit, *args, ticket)
    stored = admin.get_object(Bucket=MATERIALS, Key=f"{ctx.project}/{ticket}")["Body"]
    try:
        assert stored.read() == (
            b'{"count": 2}' if kind == "controlled_program" else b'{"count": 1}'
        )
    finally:
        stored.close()
    assert service.claim(ctx, claim) == receipt
    assert service.submit(submit, *args, ticket) == event
    with psycopg.connect(database) as db:
        assert db.execute("SELECT state,row_version FROM task").fetchall() == [("SUBMITTED", 4)]
        assert (
            db.execute("SELECT kind,attestation FROM run_executor").fetchall()
            == db.execute(
                "SELECT kind,attestation FROM executor_profile WHERE grant_id=%s", (ctx.grant,)
            ).fetchall()
        )
        assert db.execute(
            """SELECT v.producer_run,s.input_id FROM artifact_version v JOIN source_edge s
            ON s.output_id=v.id WHERE v.id=%s""",
            (ticket,),
        ).fetchall() == [(receipt.attempt.run, source)]
        assert db.execute("SELECT count(*) FROM run").fetchone() == (1,)
        assert db.execute("SELECT count(*),bool_and(closed) FROM reservation").fetchone() == (
            6,
            True,
        )
        assert db.execute("SELECT count(*) FROM receipt").fetchone() == (2,)
    with pytest.raises(Rejected, match="stale_attempt"):
        service.context(work, *args)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("UPDATE executor_profile SET online=false", "capability_unmet"),
        ("UPDATE execution_plan SET controlled_only=true", "capability_unmet"),
        (
            "UPDATE execution_plan SET controlled_only=true; UPDATE executor_profile SET kind='controlled_program'",
            "capability_unmet",
        ),
        ("UPDATE budget_account SET unit_ref='action' WHERE unit_ref='second'", "bounds_unknown"),
        ("UPDATE execution_plan SET template_seconds=NULL", "bounds_unknown"),
        ("UPDATE executor_profile SET max_seconds=NULL", "bounds_unknown"),
        ("DELETE FROM grant_material", "policy_blocked"),
        ("UPDATE executor_profile SET verified='{}'", "capability_unmet"),
        ("UPDATE executor_profile SET authorized='{}'", "capability_unmet"),
        ("UPDATE execution_plan SET permitted='{}'", "capability_unmet"),
        ("UPDATE executor_profile SET conditions=conditions-'sample'", "capability_unmet"),
        (
            """UPDATE executor_profile SET conditions='{"tool":"fixed","sample":"training"}'""",
            "capability_unmet",
        ),
        ("UPDATE executor_profile SET conditions=conditions-'tool'", "capability_unmet"),
        (
            """UPDATE executor_profile SET conditions='{"tool":"other","sample":"fresh"}'""",
            "capability_unmet",
        ),
        ("UPDATE execution_plan SET intent_seconds=NULL", "bounds_unknown"),
        ("UPDATE plan_bound SET intent_max=NULL WHERE unit_ref='second'", "bounds_unknown"),
        (
            "DELETE FROM cost_bound WHERE account_id=(SELECT id FROM budget_account WHERE unit_ref='second')",
            "bounds_unknown",
        ),
        ("DELETE FROM executor_limit WHERE unit_ref='action'", "policy_blocked"),
        ("UPDATE executor_limit SET maximum=3 WHERE unit_ref='action'", "policy_blocked"),
        ("UPDATE plan_bound SET template_max=3 WHERE unit_ref='action'", "policy_blocked"),
        ("UPDATE plan_bound SET intent_max=3 WHERE unit_ref='action'", "policy_blocked"),
        ("UPDATE budget_account SET limit_units=0 WHERE kind='project_slot'", "budget_unavailable"),
        ("UPDATE budget_account SET limit_units=0 WHERE unit_ref='action'", "budget_unavailable"),
        ("UPDATE execution_plan SET intent_ref=gen_random_uuid()", "no_permit"),
    ],
)
def test_unavailable_preserves_ready(
    database: str, matched: tuple[CommandContext, Claim], mutation: str, reason: str
) -> None:
    ctx, claim = matched
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(sql.SQL(mutation))
        before = state(db)
        resources = service.get_task(ctx, claim.task).resources
        assert not resources.claimable and resources.reason_code == reason
        if "intent_seconds" in mutation:
            assert resources.max_runtime_seconds is None
        if "intent_max=NULL" in mutation or "DELETE FROM cost_bound" in mutation:
            assert {b.unit_ref: b.maximum for b in resources.bounds}["second"] is None
        with pytest.raises(Rejected, match=reason):
            service.claim(ctx, claim)
        assert state(db) == before
        assert db.execute("SELECT count(*) FROM run_executor").fetchone() == (0,)
        if "online" in mutation:
            db.execute("UPDATE executor_profile SET online=true")
            assert service.claim(ctx, claim).attempt.generation == 1


def test_compare_task_resources(database: str, matched: tuple[CommandContext, Claim]) -> None:
    ctx, first = matched
    service = PostgresExecution(database)
    with psycopg.connect(database) as db:
        db.execute("UPDATE research_permit SET state='SUPERSEDED',version=version+1")
    _, second = stage_ready(database, ctx, max_actions=2)
    assert tuple(v.task_id for v in service.list_tasks(ctx)) == (first.task,)
    with pytest.raises(Rejected, match="forbidden"):
        service.get_task(ctx, second.task)
    with psycopg.connect(database) as db:
        plan(db, ctx, second)
        offer(db, ctx, second)
        db.execute("UPDATE execution_plan SET intent_seconds=42 WHERE task_id=%s", (second.task,))
        db.execute(
            "UPDATE plan_bound SET estimate=1 WHERE task_id=%s AND unit_ref='action'",
            (second.task,),
        )
    views = {v.task_id: v for v in service.list_tasks(ctx)}
    assert views.keys() == {first.task, second.task}
    for claim, maximum, seconds, reason in [
        (first, 4, 90, "no_permit"),
        (second, 2, 42, "eligible"),
    ]:
        detail = service.get_task(ctx, claim.task)
        resources = detail.resources
        assert replace(views[claim.task].resources, as_of=resources.as_of) == resources
        assert (resources.reason_code, resources.max_runtime_seconds) == (reason, seconds)
        assert {b.unit_ref: b.maximum for b in resources.bounds} == {
            "USD.cent": 9,
            "action": maximum,
            "second": 17,
        }
        assert all(b.basis_ref == "words@1" for b in resources.bounds)
        assert [b.estimate for b in resources.bounds if b.unit_ref == "action"] == [
            1 if claim == second else None
        ]
    receipt = service.claim(ctx, second)
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT extract(epoch FROM expires_at-issued_at) BETWEEN 0 AND 42 FROM lease"
        ).fetchone() == (True,)
        assert db.execute(
            """SELECT cap FROM reservation r JOIN budget_account a ON a.id=r.account_id
                        WHERE run_id=%s AND a.unit_ref='action'""",
            (receipt.attempt.run,),
        ).fetchone() == (2,)


@pytest.mark.parametrize("change", ["policy", "row_version"])
def test_concurrent_change_fences_discovery(
    database: str, matched: tuple[CommandContext, Claim], change: str
) -> None:
    ctx, claim = matched
    service = PostgresExecution(make_conninfo(database, application_name="stale-discovery"))
    seen = service.get_task(ctx, claim.task)
    assert seen.resources.claimable
    with psycopg.connect(database) as db, ThreadPoolExecutor(1) as pool:
        db.execute("SELECT FROM project WHERE id=%s FOR UPDATE", (ctx.project,))
        if change == "row_version":
            db.execute("UPDATE task SET row_version=row_version+1")
        else:
            db.execute("""INSERT INTO policy_version SELECT gen_random_uuid(),project_id,logical_name,version+1,
                       manifest_sha256,schema_sha256,signature_ref,approved_by FROM policy_version""")
            db.execute(
                "UPDATE project SET policy_id=(SELECT id FROM policy_version ORDER BY version DESC LIMIT 1)"
            )
        pending = pool.submit(
            service.claim,
            replace(ctx, expected_version=seen.row_version),
            replace(claim, policy=seen.policy_version),
        )
        try:
            with psycopg.connect(database, autocommit=True) as observer:
                wait_for_block(observer, "stale-discovery", db.info.backend_pid)
        finally:
            db.commit()
        with pytest.raises(
            Rejected, match="version_conflict" if change == "row_version" else "policy_changed"
        ):
            pending.result(timeout=6)
        assert db.execute("SELECT count(*) FROM run").fetchone() == (0,)
        assert db.execute("SELECT state FROM research_permit").fetchone() == ("ISSUED",)


def test_private_configuration_and_revocation(
    database: str, matched: tuple[CommandContext, Claim]
) -> None:
    ctx, claim = matched
    service = PostgresExecution(database)
    with (
        inspect_as_kernel(database, ctx.project) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE executor_profile SET kind='controlled_program'")
    with inspect_as_kernel(database, uuid4()) as db:
        assert db.execute("SELECT count(*) FROM executor_offer").fetchone() == (0,)
    service.begin_denial(next_command(ctx, 1), Denial.REVOKE, ctx.grant)
    for read in (
        lambda: service.list_tasks(ctx),
        lambda: service.get_task(ctx, claim.task),
        lambda: service.claim(ctx, claim),
    ):
        with pytest.raises(Rejected, match="forbidden"):
            read()


@pytest.mark.parametrize("table", ["executor_limit", "plan_bound"])
def test_repeated_declaration_rejected(
    database: str, matched: tuple[CommandContext, Claim], table: str
) -> None:
    ctx, claim = matched
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute(
                sql.SQL("INSERT INTO {t} SELECT * FROM {t} LIMIT 1").format(t=sql.Identifier(table))
            )
        assert state(db) == before
        assert PostgresExecution(database).get_task(ctx, claim.task).resources.claimable


def test_hidden_input_and_full_transaction_rollback(
    database: str, matched: tuple[CommandContext, Claim], objects: tuple[S3Client, S3Client]
) -> None:
    ctx, claim = matched
    service = PostgresExecution(database)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        db.execute("""CREATE FUNCTION abort_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
                      BEGIN RAISE EXCEPTION 'injected error'; END $$;
                      CREATE TRIGGER abort_delivery BEFORE INSERT ON receipt FOR EACH ROW EXECUTE FUNCTION abort_delivery()""")
        with pytest.raises(psycopg.errors.RaiseException, match="injected error"):
            service.claim(ctx, claim)
        assert state(db) == before
        for table in ("run_executor", "issued_context"):
            assert db.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (0,)
        db.execute("DROP TRIGGER abort_delivery ON receipt")
        add_input(database, objects[0], ctx, claim, "hidden", b"fixture only")
        hint = service.get_task(ctx, claim.task)
        assert hint.resources.reason_code == "policy_blocked"
        with pytest.raises(Rejected, match="policy_blocked"):
            service.claim(ctx, claim)
        assert state(db) == before
