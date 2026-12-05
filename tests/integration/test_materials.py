"""DEV-009 private commands, real versioned S3 and a fresh migrated PostgreSQL database."""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import psycopg
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from psycopg import sql

from eureka.dare.domain.authority import (
    CommandContext,
    Consent,
    Denial,
    MaterialConsent,
    Rejected,
    Scope,
)
from eureka.dare.domain.execution import Claim
from eureka.dare.domain.materials import MaterialObject, Upload
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_execution import PostgresExecution
from eureka.material_buckets import HIDDEN, MATERIALS, QUARANTINE

from .authority_support import create, inspect_as_kernel, next_command
from .execution_support import COST, refresh_permit, stage_ready, state

OBSERVATION = b'{"count":2}'


def add_input(
    database: str,
    admin: S3Client,
    ctx: CommandContext,
    claim: Claim,
    visibility: str,
    data: bytes,
    *,
    position: int = 0,
) -> UUID:
    ref = uuid4()
    bucket = HIDDEN if visibility == "hidden" else MATERIALS
    version = admin.put_object(
        Bucket=bucket,
        Key=f"{ctx.project}/{ref}",
        Body=data,
        ContentType="text/plain",
        IfNoneMatch="*",
    )["VersionId"]
    with psycopg.connect(database) as db:
        db.execute(
            "INSERT INTO artifact_version VALUES (%s,%s,%s,%s,%s,'text/plain',%s,%s,NULL)",
            (
                ctx.project,
                ref,
                version,
                hashlib.sha256(data).hexdigest(),
                len(data),
                visibility,
                claim.policy,
            ),
        )
        db.execute(
            "INSERT INTO task_input VALUES (%s,%s,%s,%s)", (ctx.project, claim.task, position, ref)
        )
    return ref


def upload_spec(claim: Claim, content: bytes = OBSERVATION) -> Upload:
    return Upload(
        "structured_observation",
        "store@1",
        claim.policy,
        hashlib.sha256(content).hexdigest(),
        len(content),
    )


def test_context_submit_retry_and_source(
    database: str,
    ready: tuple[CommandContext, Claim],
    synthetic_admission: None,
    objects: tuple[S3Client, S3Client],
) -> None:
    admin, proxy = objects
    store = MaterialStore(proxy, QUARANTINE, MATERIALS)
    service = PostgresExecution(database, store)
    ctx, claim = ready
    raw = b"approved research input"
    source = add_input(database, admin, ctx, claim, "public", raw)
    receipt = service.claim(ctx, claim)
    args = (claim.workflow, claim.task, receipt.attempt)
    work = next_command(ctx, 3)
    # A later current S3 version must never change already-issued bytes.
    admin.put_object(
        Bucket=MATERIALS, Key=f"{ctx.project}/{source}", Body=b"later", ContentType="text/plain"
    )
    issued = service.context(work, *args)
    assert [(i.ref, i.sha256, i.content) for i in issued.items] == [
        (source, hashlib.sha256(raw).hexdigest(), raw.decode())
    ]
    spec = upload_spec(claim)
    ticket = service.init_upload(work, *args, spec)
    assert service.init_upload(work, *args, spec) == ticket
    with pytest.raises(Rejected, match="object_not_ready"):
        service.submit(next_command(ctx, 3), *args, ticket)
    with pytest.raises(Rejected, match="hash_mismatch"):
        service.upload(work, *args, ticket, b"wrong")
    service.upload(work, *args, ticket, OBSERVATION)
    PostgresBudget(database).hold_effect(
        next_command(ctx, 3), receipt.attempt.run, COST, uuid4(), 3
    )
    with pytest.raises(Rejected, match="already_uploaded"):
        service.upload(work, *args, ticket, OBSERVATION)
    submit = next_command(ctx, 3)
    with psycopg.connect(database, autocommit=True) as db:
        before = state(db)
        db.execute("""CREATE FUNCTION fail_submit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'submit fault'; END $$;
            CREATE TRIGGER fail_submit BEFORE INSERT ON source_edge FOR EACH ROW EXECUTE FUNCTION fail_submit()""")
        with pytest.raises(psycopg.errors.RaiseException, match="submit fault"):
            service.submit(submit, *args, ticket)
        assert state(db) == before
        assert db.execute("SELECT FROM artifact_version WHERE id=%s", (ticket,)).fetchone() is None
        assert service.context(work, *args) == issued
        durable = admin.head_object(Bucket=MATERIALS, Key=f"{ctx.project}/{ticket}")["VersionId"]
        with pytest.raises(Rejected, match="forbidden"):
            service.discard_expired_upload(work, ticket)
        db.execute("DROP TRIGGER fail_submit ON source_edge")
        event = service.submit(submit, *args, ticket)
        assert service.submit(submit, *args, ticket) == event
        db.execute("UPDATE upload_ticket SET expires_at=clock_timestamp()-interval '3 days'")
        with pytest.raises(Rejected, match="forbidden"):
            service.discard_expired_upload(work, ticket)
        assert db.execute("SELECT state,row_version FROM task").fetchone() == ("SUBMITTED", 4)
        assert db.execute("SELECT closed_at IS NOT NULL,close_reason FROM lease").fetchone() == (
            True,
            "completed",
        )
        assert db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE id=%s", (COST,)
        ).fetchone() == (0, 3, 3)
        assert db.execute(
            "SELECT count(*) FROM reservation WHERE NOT closed OR remaining<>unknown_held"
        ).fetchone() == (0,)
        assert (
            db.execute("""SELECT v.object_version,v.sha256,v.producer_run,s.input_id,e.event_type
            FROM artifact_version v JOIN source_edge s ON s.output_id=v.id JOIN domain_event e ON e.id=s.event_id""").fetchall()
            == [(durable, spec.sha256, receipt.attempt.run, source, "Artifact.Submitted")]
        )
        assert db.execute(
            """SELECT count(*) FROM receipt r JOIN outbox o ON o.event_id=r.event_id
            WHERE r.event_id=%s""",
            (event,),
        ).fetchone() == (1,)
        with pytest.raises(Rejected, match="stale_attempt"):
            service.context(work, *args)
    with (
        inspect_as_kernel(database, ctx.project) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE artifact_version SET sha256=repeat('0',64)")

    # A new consent selects the output. Provenance may disclose only endpoints
    # present in this subsequent Run's own immutable input manifest.
    consent = Consent(uuid4(), ctx.actor, 1, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1))
    service.issue_grant(
        next_command(ctx, 0),
        consent,
        materials=MaterialConsent(
            "material@1",
            "store@1",
            "selected_inputs",
            ("structured_observation",),
            100,
            (ticket, source),
        ),
    )
    reader, follow = stage_ready(database, ctx)
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE task_material SET input_mode='selected_inputs' WHERE task_id=%s", (follow.task,)
        )
        db.execute(
            "INSERT INTO task_input VALUES (%s,%s,0,%s),(%s,%s,1,%s)",
            (ctx.project, follow.task, ticket, ctx.project, follow.task, source),
        )
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'tasks:work'),claim_limit=1 WHERE id=%s",
            (consent.id,),
        )
    reader = replace(reader, grant=consent.id)
    follow_args = (follow.workflow, follow.task, service.claim(reader, follow).attempt)
    read = next_command(reader, 3)
    assert service.sources(read, *follow_args, ticket) == (source,)
    assert service.context(read, *follow_args).items[0].content == OBSERVATION.decode()
    with pytest.raises(Rejected, match="forbidden"):
        service.sources(read, *follow_args, uuid4())


def test_project_source_and_hidden_boundaries(
    database: str,
    ready: tuple[CommandContext, Claim],
    synthetic_admission: None,
    objects: tuple[S3Client, S3Client],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="eureka")
    ctx, claim = ready
    admin, proxy = objects
    hidden = add_input(database, admin, ctx, claim, "hidden", b"hidden-sentinel")
    key = f"{ctx.project}/{hidden}"
    with pytest.raises(ClientError) as denied:
        proxy.get_object(Bucket=HIDDEN, Key=key)
    assert denied.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    service = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    with psycopg.connect(database) as db:
        before = state(db)
        with pytest.raises(Rejected, match="material_scope"):
            service.claim(ctx, claim)
        assert state(db) == before
        assert db.execute("SELECT count(*) FROM issued_context").fetchone() == (0,)
    other, second = stage_ready(database, create(database).ctx)
    args = (second.workflow, second.task, service.claim(other, second).attempt)
    work = next_command(other, 3)
    assert service.context(work, *args).items == ()
    with inspect_as_kernel(database, other.project) as db:
        assert not db.execute("SELECT FROM artifact_version WHERE id=%s", (hidden,)).fetchall()
        with pytest.raises(psycopg.errors.RaiseException, match="sealed or invalid"):
            db.execute(
                "INSERT INTO grant_input VALUES (%s,%s,1,%s)", (other.project, other.grant, hidden)
            )
    with psycopg.connect(database) as db, pytest.raises(psycopg.errors.ForeignKeyViolation):
        db.execute(
            "INSERT INTO task_input VALUES (%s,%s,0,%s)", (other.project, second.task, hidden)
        )
    with pytest.raises(Rejected, match="forbidden"):
        service.submit(work, *args, hidden)
    with pytest.raises(Rejected) as refused:
        service.context(next_command(ctx, 3), *args)
    with psycopg.connect(database) as db:
        # Check observable refusals, logs and the other tenant's durable receipts against
        # both the private object's locator and its synthetic content.
        visible = str(refused.value) + caplog.text + str(service.claim(other, second))
        for table in ("receipt", "audit"):
            visible += str(
                db.execute(
                    sql.SQL("SELECT * FROM {} WHERE project_id=%s").format(sql.Identifier(table)),
                    (other.project,),
                ).fetchall()
            )
        for secret in (str(hidden), "hidden-sentinel"):
            assert secret not in visible


def test_content_scope_selected_input_and_expiry(
    database: str,
    ready: tuple[CommandContext, Claim],
    synthetic_admission: None,
    objects: tuple[S3Client, S3Client],
) -> None:
    ctx, claim = ready
    admin, proxy = objects
    service = PostgresExecution(database, MaterialStore(proxy, QUARANTINE, MATERIALS))
    selected = add_input(database, admin, ctx, claim, "restricted", b"selected research material")
    with psycopg.connect(database, autocommit=True) as db:
        db.execute("UPDATE task_material SET input_mode='selected_inputs'")
        db.execute("UPDATE grant_material SET input_mode='selected_inputs'")
        with pytest.raises(Rejected, match="material_scope"):
            service.claim(ctx, claim)
        consent = Consent(
            uuid4(), ctx.actor, 1, (Scope.READ,), datetime.now(UTC) + timedelta(hours=1)
        )
        material = MaterialConsent(
            "material@1",
            "store@1",
            "selected_inputs",
            ("structured_observation",),
            8192,
            (selected,),
        )
        grant_cmd = next_command(ctx, 0)
        event = service.issue_grant(grant_cmd, consent, materials=material)
        assert service.issue_grant(grant_cmd, consent, materials=material) == event
        with pytest.raises(Rejected, match="command_conflict"):
            service.issue_grant(grant_cmd, consent, materials=replace(material, selected=()))
        # The executor's work scope and capacity remain isolated DEV-010 fixture inputs.
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'tasks:work'),claim_limit=1 WHERE id=%s",
            (consent.id,),
        )
        claim = refresh_permit(db, ctx, claim)
        ctx = replace(next_command(ctx, 2), grant=consent.id)
        args = (claim.workflow, claim.task, service.claim(ctx, claim).attempt)
        work = next_command(ctx, 3)
        assert service.context(work, *args).items[0].ref == selected
        spec = upload_spec(claim)
        for wrong in (
            replace(spec, destination="elsewhere"),
            replace(spec, kind="diagnostic_log"),
            replace(spec, schema=uuid4()),
        ):
            with pytest.raises(Rejected, match="material_scope"):
                service.init_upload(work, *args, wrong)
        with pytest.raises(Rejected, match="upload_limit"):
            service.init_upload(work, *args, replace(spec, length=8193))
        secret = b'{"count":2,"private":"synthetic-sentinel"}'
        ticket = service.init_upload(work, *args, upload_spec(claim, secret))
        service.upload(work, *args, ticket, secret)
        with pytest.raises(Rejected, match="schema_mismatch"):
            service.submit(next_command(ctx, 3), *args, ticket)
        assert db.execute("SELECT FROM artifact_version WHERE id=%s", (ticket,)).fetchone() is None
        db.execute("UPDATE upload_ticket SET expires_at=clock_timestamp()")
        with pytest.raises(Rejected, match="ticket_expired"):
            service.upload(work, *args, ticket, secret)
        second = service.init_upload(next_command(ctx, 3), *args, spec)
        key = f"{ctx.project}/{second}"
        admin.put_object(
            Bucket=QUARANTINE, Key=key, Body=b'{"count":9}', ContentType=spec.media_type
        )
        with pytest.raises(Rejected, match="hash_mismatch"):
            service.submit(next_command(ctx, 3), *args, second)
        assert (
            db.execute(
                "SELECT FROM domain_event WHERE position(%s IN payload_bytes)>0",
                (b"synthetic-sentinel",),
            ).fetchone()
            is None
        )


@pytest.mark.parametrize("operation", ["read", "submit"])
def test_revoke_during_object_io(
    database: str,
    ready: tuple[CommandContext, Claim],
    synthetic_admission: None,
    objects: tuple[S3Client, S3Client],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    ctx, claim = ready
    admin, proxy = objects
    store = MaterialStore(proxy, QUARANTINE, MATERIALS)
    service = PostgresExecution(database, store)
    add_input(database, admin, ctx, claim, "public", b"approved input")
    args = (claim.workflow, claim.task, service.claim(ctx, claim).attempt)
    work = next_command(ctx, 3)
    ticket = service.init_upload(work, *args, upload_spec(claim))
    service.upload(work, *args, ticket, OBSERVATION)
    fetched, resume = Event(), Event()
    manager = Consent(
        uuid4(), ctx.actor, 1, (Scope.READ, Scope.ADMIN), datetime.now(UTC) + timedelta(hours=1)
    )
    service.issue_grant(next_command(ctx, 0), manager)
    maintenance = replace(next_command(ctx, 0), grant=manager.id)

    def barrier() -> None:
        fetched.set()
        assert resume.wait(8)

    read = store.read

    def delayed_read(project: UUID, obj: MaterialObject) -> str:
        data = read(project, obj)
        barrier()
        return data

    promote = store.promote

    def delayed_promote(
        project: UUID, ref: UUID, sha256: str, length: int, fields: dict[str, object]
    ) -> str:
        version = promote(project, ref, sha256, length, fields)
        barrier()
        return version

    monkeypatch.setattr(store, "read", delayed_read)
    monkeypatch.setattr(store, "promote", delayed_promote)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(
            lambda: (
                service.context(work, *args)
                if operation == "read"
                else service.submit(next_command(ctx, 3), *args, ticket)
            )
        )
        try:
            assert fetched.wait(8)
            service.begin_denial(next_command(ctx, 1), Denial.REVOKE, ctx.grant)
        finally:
            resume.set()
        with pytest.raises(Rejected, match="forbidden"):
            future.result(timeout=8)
    with pytest.raises(Rejected, match="forbidden"):
        service.context(work, *args)
    with pytest.raises(Rejected, match="forbidden"):
        service.upload(work, *args, ticket, OBSERVATION)
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM artifact_version WHERE producer_run IS NOT NULL"
        ).fetchone() == (0,)
        assert db.execute("SELECT state FROM task").fetchone() == ("LEASED",)
        if operation == "submit":
            # The private copy was already written when revocation won. It cannot
            # become authoritative and is collectable after the retention window.
            with pytest.raises(Rejected, match="forbidden"):
                service.discard_expired_upload(maintenance, ticket)
            db.execute("UPDATE upload_ticket SET expires_at=clock_timestamp()-interval '3 days'")
            db.commit()
            service.discard_expired_upload(maintenance, ticket)
            with pytest.raises(ClientError) as gone:
                admin.head_object(Bucket=MATERIALS, Key=f"{ctx.project}/{ticket}")
            assert gone.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
