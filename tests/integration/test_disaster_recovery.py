"""TC-13/34/35: a real closed database and object archive recovered on isolated storage."""

import hashlib
import json
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from os import environ
from pathlib import Path
from uuid import UUID, uuid4

import boto3
import psycopg
import pytest
from alembic.config import Config
from botocore.exceptions import ClientError
from cryptography.fernet import Fernet, InvalidToken
from mypy_boto3_s3 import S3Client
from psycopg import sql
from psycopg.conninfo import make_conninfo

from eureka.dare.application import deny
from eureka.dare.arp import Call
from eureka.dare.domain.authority import CommandContext, Consent, Denial, Rejected, Scope
from eureka.dare.domain.claims import AnalysisMode, Assessment, JudgmentDisposition, JudgmentSpec
from eureka.dare.domain.workflow import Revision, WorkflowState
from eureka.dare.global_operations import GlobalOperations
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import GLOBAL_GATE
from eureka.dare.postgres_budget import PostgresBudget
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_events import EventWorker, worker_role
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_publications import PostgresPublications
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.postgres_workflow import PostgresWorkflow
from eureka.dare.research_foundation import Program, ResearchDraft
from eureka.deny_ledger import IndependentLedger, provision_ledger
from eureka.disaster_recovery import recover, retire
from eureka.governance import Governance
from eureka.material_buckets import HIDDEN, MATERIALS, QUARANTINE, provision
from eureka.paired_backup import Pair, new_target, read_version, references
from eureka.recovery import scanner_role

from .authority_support import actor, consent, create, next_command
from .execution_support import COST, offer, plan, profile, stage_ready
from .test_confirmation import run_confirmation
from .test_events import drain
from .test_research_reads import credential
from .test_strategy_versioning import grant


@contextmanager
def vault(source: str) -> Iterator[IndependentLedger]:
    name = "vault_" + uuid4().hex
    writer = "writer_" + uuid4().hex
    password = uuid4().hex
    admin = make_conninfo(
        host="deny-vault",
        dbname="postgres",
        user="vault_provisioner",
        password=environ["TEST_VAULT_PASSWORD"],
    )
    with psycopg.connect(source) as db:
        lineage = db.execute("SELECT lineage FROM recovery_control").fetchall()[0][0]
    with psycopg.connect(admin, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        db.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(writer), sql.Literal(password)
            )
        )
        try:
            with psycopg.connect(make_conninfo(admin, dbname=name)) as owner:
                provision_ledger(owner, lineage, writer)
            yield IndependentLedger(
                source,
                make_conninfo(admin, dbname=name, user=writer, password=password),
                lineage,
                Fernet.generate_key(),
            )
        finally:
            db.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            db.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(writer)))


@contextmanager
def destination(admin: str) -> Iterator[str]:
    target = new_target(admin, Config("alembic.ini"))
    with psycopg.connect(target) as db:
        name = db.info.dbname
        oid = db.execute("SELECT oid FROM pg_database WHERE datname=current_database()").fetchall()[
            0
        ][0]
    try:
        yield target
    finally:
        with psycopg.connect(admin, autocommit=True) as db:
            db.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            for role in (worker_role(name), scanner_role(name), "eureka_kernel_" + str(oid)):
                db.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def prepare_judgment(source: str) -> tuple[CommandContext, CommandContext, CommandContext, UUID]:
    with psycopg.connect(source) as db:
        project, author, primary = db.execute(
            "SELECT project_id,actor_id,grant_id FROM audit WHERE operation='create_project'"
        ).fetchall()[0]
        analysis, snapshot = db.execute(
            "SELECT id,snapshot_id FROM confirmation_analysis WHERE mode='formal'"
        ).fetchall()[0]
        claim = db.execute(
            "SELECT id FROM claim_head WHERE visibility='public' LIMIT 1"
        ).fetchall()[0][0]
    ctx = CommandContext(project, author, primary, 1, 0, 0, 0, uuid4(), uuid4())
    reviewer = grant(source, ctx, Scope.PUBLICATION_REVIEW)
    publisher = grant(source, ctx, Scope.PUBLICATION_APPROVE, Scope.RESEARCH_READ)
    with psycopg.connect(source) as db:
        for human in (reviewer, publisher):
            db.execute(
                "INSERT INTO publication_human VALUES (%s,%s,%s)",
                (project, human.actor, human.grant),
            )
    spec = JudgmentSpec(
        claim,
        analysis,
        snapshot,
        "paired@1",
        (analysis,),
        0,
        Assessment.INCONCLUSIVE,
        JudgmentDisposition.CONTINUE,
        AnalysisMode.PREREGISTERED,
        "synthetic detail",
        "shared scorer",
        "new population",
        "synthetic",
        1,
        "paired@1",
        2,
        (),
    )
    judgment = PostgresClaims(source).append_judgment(next_command(ctx, 0), spec).judgment_ref
    return ctx, reviewer, publisher, judgment


def review_publication(source: str, reviewer: CommandContext, judgment: UUID) -> tuple[UUID, Call]:
    service = PostgresPublications(source)
    projection = service.preview(reviewer, judgment)["public_projection_ref"]
    review = service.record_review(
        next_command(reviewer, 0), judgment, projection, "approve", "verified evidence"
    )
    call = Call(
        "publishReviewedJudgment",
        "",
        uuid4().hex,
        "fixture-publisher",
        "",
        dict(
            judgment_ref=str(judgment),
            independent_review_ref=review["review_ref"],
            public_projection_ref=projection,
            reason="reviewed exact version",
        ),
        {},
    )
    return UUID(review["review_ref"]), call


def publish(source: str, publisher: CommandContext, ref: UUID, call: Call) -> None:
    host = Governance(
        source,
        publisher.project,
        "a" * 32,
        (credential(publisher, "fixture-publisher", tuple(Scope)),),
    )
    assert host.dispatch(call)["publication_ref"] == str(ref)
    assert PostgresPublications(source).released_projection(publisher, ref)


def reopen(
    source: str,
    operator: CommandContext,
    reviewer: CommandContext,
    generation: int,
    ledger: IndependentLedger,
) -> UUID:
    ops = GlobalOperations(source)
    review = replace(next_command(reviewer, generation), global_generation=generation)
    apply = replace(next_command(operator, generation), global_generation=generation)
    approval = ops.approve_resume(review, "isolated risk checks complete", ledger)
    with pytest.raises(Rejected):
        ops.resume_all(replace(review, command_id=uuid4()), approval, ledger)
    return ops.resume_all(apply, approval, ledger)


@pytest.mark.parametrize(
    "snapshot_stage", ["published", "reviewed", "judged", "research_withdrawn"]
)
def test_old_pair_keeps_denials(
    snapshot_stage: str,
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, _ = objects

    def seed(project: UUID, ref: UUID, visibility: str) -> tuple[str, str, int]:
        data = json.dumps({"fixture": visibility, "ref": str(ref)}).encode()
        version = original.put_object(
            Bucket=HIDDEN if visibility == "hidden" else MATERIALS,
            Key=f"{project}/{ref}",
            Body=data,
            ContentType="application/json",
        )["VersionId"]
        return version, hashlib.sha256(data).hexdigest(), len(data)

    run_confirmation(database, "reclaim", monkeypatch, material_object=seed)
    ctx, publication_reviewer, publisher, judgment = prepare_judgment(database)
    assert PostgresClaims(database).get_record(ctx, judgment, role="agent")
    with psycopg.connect(database) as db:
        goal_id, source_id = db.execute(
            "SELECT goal_id,source_id FROM planned_window WHERE project_id=%s LIMIT 1",
            (ctx.project,),
        ).fetchall()[0]
    study_draft = ResearchDraft(
        goal_ref=goal_id,
        record_id=goal_id,
        source_refs=(source_id,),
        payload=Program(scope="bounded synthetic recovery", category="primary", account_refs=()),
    )
    study_command = next_command(ctx, 0)
    study_version = PostgresResearchFoundation(
        database, MaterialStore(objects[1], QUARANTINE, MATERIALS)
    ).record_research_version(study_command, study_draft)
    with psycopg.connect(database) as db:
        saved_study = db.execute(
            "SELECT sha256,source_refs,payload FROM research_version WHERE version_ref=%s",
            (study_version,),
        ).fetchall()[0]
    ref = uuid4()
    if snapshot_stage != "judged":
        ref, call = review_publication(database, publication_reviewer, judgment)
    if snapshot_stage == "published":
        publish(database, publisher, ref, call)
    work, claim = stage_ready(database, create(database).ctx)
    with psycopg.connect(database) as db:
        plan(db, work, claim)
        profile(db, work, "simulated")
        offer(db, work, claim)
        original_receipt = db.execute("SELECT encrypted FROM arp_receipt").fetchall()
    run = PostgresExecution(database).claim(work, claim).attempt.run
    PostgresBudget(database).hold_effect(next_command(work, 3), run, COST, uuid4(), 1)
    victim = grant(database, ctx, Scope.RESEARCH_READ)
    operator = create(database, ops=True).ctx
    reviewer = replace(operator, actor=actor(database, governance=True, ops=True), grant=uuid4())
    fenced_workflow = uuid4()
    PostgresWorkflow(database).revise(next_command(operator, 0), fenced_workflow, Revision("root"))
    ops = GlobalOperations(database)
    review_grant = consent(reviewer)
    ops.issue_grant(
        next_command(operator, 0),
        replace(review_grant, expires_at=review_grant.expires_at - timedelta(days=1)),
    )
    with (
        vault(database) as ledger,
        destination(database) as target,
        closing(
            boto3.client("s3", endpoint_url="http://restore-objects:8333", region_name="us-east-1")
        ) as restored,
        closing(
            boto3.client(
                "s3",
                endpoint_url="http://restore-objects:8333",
                region_name="us-east-1",
                aws_access_key_id=environ["MATERIAL_ACCESS_KEY"],
                aws_secret_access_key=environ["MATERIAL_SECRET_KEY"],
            )
        ) as material_reader,
    ):
        provision(restored)
        key = Fernet.generate_key()
        pair = Pair(tmp_path, uuid4(), key)
        with pytest.raises(Rejected, match="forbidden"):
            ops.stop_all(next_command(ctx, 0), ledger)
        pending = ops.begin_denial(next_command(operator, 0), Denial.STOP_ALL, GLOBAL_GATE)
        with pytest.raises(Rejected, match="gate_closed"):
            PostgresPublications(database).released_projection(publisher, ref)
        bad = IndependentLedger(
            database, make_conninfo(ledger.vault, port=1), ledger.lineage, Fernet.generate_key()
        )
        with pytest.raises(psycopg.OperationalError):
            bad.append_and_verify(pending)
        with pytest.raises(Rejected):
            ops.approve_resume(next_command(operator, 0), "pending", ledger)
        receipt = ledger.append_and_verify(pending)
        assert ledger.append_and_verify(pending) == receipt
        ops.confirm_denial(pending, receipt)
        with (
            psycopg.connect(ledger.vault) as writer,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            writer.execute("DELETE FROM deny_vault.entry")
        pair.backup(database, original, ledger)
        with pytest.raises(psycopg.OperationalError):
            reopen(database, operator, reviewer, 1, bad)
        resume_event = reopen(database, operator, reviewer, 1, ledger)
        if snapshot_stage == "judged":
            ref, call = review_publication(
                database, replace(publication_reviewer, global_generation=2), judgment
            )
        if snapshot_stage != "published":
            publish(database, replace(publisher, global_generation=2), ref, call)
        current = replace(ctx, global_generation=2)
        if snapshot_stage == "research_withdrawn":
            PostgresResearchFoundation(
                database, MaterialStore(objects[1], QUARANTINE, MATERIALS)
            ).retract_research_version(
                next_command(current, 0), study_version, "synthetic withdrawal"
            )
            ops.stop_all(next_command(replace(operator, global_generation=2), 2), ledger)
            incident = retire(database, ledger)
            with pytest.raises(Rejected, match="snapshot_inventory_mismatch"):
                recover(pair, target, restored, ledger, incident, material_reader=material_reader)
            with psycopg.connect(target) as db, psycopg.connect(ledger.vault) as journal:
                assert db.execute(
                    "SELECT phase,state FROM recovery_control,global_gate"
                ).fetchone() == ("loading", "stopped")
                assert journal.execute("SELECT count(*) FROM deny_vault.activation").fetchone() == (
                    0,
                )
            return
        assert ops.current_policy(replace(victim, global_generation=2))
        later = Consent(
            uuid4(), victim.actor, 1, (Scope.READ,), datetime.now(UTC) + timedelta(minutes=5)
        )
        ops.issue_grant(next_command(current, 0), later)
        deny(ops, ledger, next_command(current, 1), Denial.REVOKE, later.id)
        deny(ops, ledger, next_command(current, 1), Denial.REVOKE, victim.grant)
        PostgresPublications(database).withdraw(
            next_command(replace(publisher, global_generation=2), 2), ref, "withdrawn", ledger
        )
        active_work = replace(work, global_generation=2)
        pause_workflow = replace(
            next_command(replace(operator, global_generation=2), 1), causation_id=resume_event
        )
        workflow_event = PostgresWorkflow(database).control(
            pause_workflow, fenced_workflow, WorkflowState.PAUSED
        )
        deny(ops, ledger, next_command(active_work, 0), Denial.PAUSE, work.project)
        ops.resume_project(next_command(replace(active_work, project_generation=1), 1))
        late_operator = replace(operator, grant=uuid4(), global_generation=2)
        late_auth = consent(late_operator)
        ops.issue_grant(
            next_command(replace(operator, global_generation=2), 0),
            replace(late_auth, expires_at=late_auth.expires_at - timedelta(days=1)),
        )
        ops.stop_all(replace(next_command(late_operator, 2), causation_id=workflow_event), ledger)
        drain(EventWorker(database))
        with psycopg.connect(database) as db:
            victim_event = db.execute(
                """SELECT e.id FROM domain_event e JOIN outbox o ON e.id=o.event_id
                WHERE e.event_type='Authorization.Revoked' AND e.aggregate_id=%s
                AND o.delivered_at IS NOT NULL""",
                (victim.grant,),
            ).fetchall()[0][0]
            original_consumers = db.execute(
                "SELECT consumer FROM event_inbox WHERE namespace='domain' AND event_id=%s ORDER BY consumer",
                (victim_event,),
            ).fetchall()
            assert original_consumers
        incident = retire(database, ledger)
        with pytest.raises(Rejected):
            reopen(database, operator, reviewer, 3, ledger)
        with pytest.raises(InvalidToken):
            recover(
                Pair(tmp_path, pair.id, Fernet.generate_key()),
                target,
                restored,
                ledger,
                incident,
                material_reader=material_reader,
            )
        with pytest.raises(psycopg.OperationalError):
            recover(pair, target, restored, bad, incident, material_reader=material_reader)
        with psycopg.connect(database) as db:
            reference = next(references(db))
        item = pair.directory / f"{reference.project}-{reference.id}"
        saved = item.read_bytes()
        item.unlink()
        with pytest.raises(FileNotFoundError):
            recover(pair, target, restored, ledger, incident, material_reader=material_reader)
        with psycopg.connect(target) as db:
            assert db.execute(
                "SELECT state,phase FROM global_gate,recovery_control"
            ).fetchone() == ("stopped", "loading")
        item.write_bytes(saved)
        other = Pair(tmp_path, uuid4(), key)
        other.directory.mkdir()
        other.write("database", b"wrong pair")
        archive = pair.directory / "database"
        archived = archive.read_bytes()
        archive.write_bytes((other.directory / "database").read_bytes())
        with pytest.raises(Rejected, match="pair_mismatch"):
            recover(pair, target, restored, ledger, incident, material_reader=material_reader)
        archive.write_bytes(archived)
        with pytest.raises(Rejected, match="object_access_exposed"):
            recover(pair, target, restored, ledger, incident, material_reader=restored)
        report = recover(pair, target, restored, ledger, incident, material_reader=material_reader)
        assert report == recover(
            pair, target, restored, ledger, incident, material_reader=material_reader
        )
        assert report["objects"] == 3 and report["denials"] == 5 and report["residual_unknown"] == 1
        generation = int(str(report["generation"]))
        with psycopg.connect(target) as db:
            assert (
                db.execute(
                    "SELECT sha256,source_refs,payload FROM research_version WHERE version_ref=%s",
                    (study_version,),
                ).fetchone()
                == saved_study
            )
            assert db.execute(
                "SELECT result_ref FROM research_command WHERE command_id=%s",
                (study_command.command_id,),
            ).fetchone() == (study_version,)
            for obj in references(db):
                assert obj.version != obj.logical
                assert (
                    json.loads(read_version(restored, obj, obj.version))["fixture"]
                    == obj.visibility
                )
            assert (
                db.execute(
                    "SELECT count(*) FROM event_inbox WHERE namespace LIKE 'projection:%'"
                ).fetchall()[0][0]
                > 0
            )
        with pytest.raises(Rejected):
            GlobalOperations(target).current_policy(replace(ctx, global_generation=generation))
        reopen(target, operator, reviewer, generation, ledger)
        with pytest.raises(Rejected, match="stale_generation"):
            GlobalOperations(target).current_policy(current)
        fresh = replace(ctx, global_generation=generation + 1)
        assert GlobalOperations(target).current_policy(fresh)
        with pytest.raises(Rejected, match="not_found"):
            PostgresClaims(target).get_record(fresh, judgment, role="agent")
        with pytest.raises(Rejected, match="not_found"):
            review_publication(
                target, replace(publication_reviewer, global_generation=generation + 1), judgment
            )
        with pytest.raises(Rejected, match="forbidden"):
            GlobalOperations(target).current_policy(
                replace(victim, global_generation=generation + 1)
            )
        with pytest.raises(Rejected, match="not_found"):
            PostgresPublications(target).released_projection(
                replace(publisher, global_generation=generation + 1), ref
            )
        with closing(
            boto3.client(
                "s3",
                endpoint_url="http://restore-objects:8333",
                region_name="us-east-1",
                aws_access_key_id=environ["MATERIAL_ACCESS_KEY"],
                aws_secret_access_key=environ["MATERIAL_SECRET_KEY"],
            )
        ) as proxy:
            with psycopg.connect(target) as db:
                hidden = next(o for o in references(db) if o.visibility == "hidden")
            with pytest.raises(ClientError) as denied:
                read_version(proxy, hidden, hidden.version)
            assert denied.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
        with psycopg.connect(target) as db:
            report = db.execute("SELECT report FROM recovery_control").fetchall()[0][0]
            assert report["rto_seconds"] >= report["verification_seconds"] > 0
            assert db.execute(
                "SELECT pgp_sym_decrypt(pgp_sym_encrypt('restored','fixture'),'fixture')"
            ).fetchone() == ("restored",)
            assert db.execute(
                "SELECT encrypted FROM arp_receipt"
            ).fetchall() == original_receipt and (snapshot_stage != "published" or original_receipt)
            epoch = db.execute("SELECT epoch FROM recovery_control").fetchall()[0][0]
            assert db.execute("SELECT target FROM absent_denial").fetchall() == [(later.id,)]
        with pytest.raises(Rejected, match="recovered_denial"):
            GlobalOperations(target).issue_grant(next_command(fresh, 0), later)
        keys = ledger.runtime_keys(incident, epoch)
        roster = (
            credential(
                replace(publisher, global_generation=generation + 1), "fresh-operator", tuple(Scope)
            ),
        )
        read = Call(
            "readPublication", "", "", "fresh-operator", "", dict(publication_ref=str(ref)), {}
        )
        with pytest.raises(Rejected, match="invalid_credential"):
            Governance(target, ctx.project, "a" * 32, roster).dispatch(read)
        with pytest.raises(Rejected, match="not_found"):
            Governance(target, ctx.project, keys.evidence, roster).dispatch(read)
        restored_work = replace(work, global_generation=generation + 1, project_generation=2)
        with pytest.raises(Rejected, match="gate_closed"):
            GlobalOperations(target).current_policy(restored_work)
        GlobalOperations(target).resume_project(next_command(restored_work, 2))
        assert (
            PostgresWorkflow(target).control(
                replace(pause_workflow, global_generation=generation + 1),
                fenced_workflow,
                WorkflowState.PAUSED,
            )
            == workflow_event
        )
        PostgresWorkflow(target).control(
            next_command(replace(operator, global_generation=generation + 1), 2),
            fenced_workflow,
            WorkflowState.ACTIVE,
        )
        with pytest.raises(Rejected, match="forbidden"):
            GlobalOperations(target).current_policy(
                replace(late_operator, global_generation=generation + 1)
            )
        drain(EventWorker(target))
        with psycopg.connect(target) as db:
            assert (
                db.execute(
                    "SELECT consumer FROM event_inbox WHERE namespace='domain' AND event_id=%s ORDER BY consumer",
                    (victim_event,),
                ).fetchall()
                == original_consumers
            )
            assert db.execute(
                """SELECT array_agg(e.aggregate_version ORDER BY e.aggregate_version),
                bool_and(o.delivered_at IS NOT NULL AND o.terminal_reason IS NULL)
                FROM domain_event e JOIN outbox o ON o.event_id=e.id AND o.destination='domain'
                WHERE e.aggregate_type='publication' AND e.aggregate_id=%s""",
                (ref,),
            ).fetchone() == ([1, 2, 3], True)
            assert db.execute("""SELECT array_agg(e.aggregate_version ORDER BY e.aggregate_version),
                  bool_and(o.delivered_at IS NOT NULL AND o.terminal_reason IS NULL)
                  FROM domain_event e JOIN outbox o ON o.event_id=e.id AND o.destination='domain'
                  WHERE e.aggregate_type='global_gate'""").fetchone() == ([1, 2, 3, 4], True)
        print(json.dumps(report, sort_keys=True))


def test_paused_operator_project_can_reopen_global_gate(database: str) -> None:
    operator = create(database, ops=True).ctx
    peer = replace(operator, actor=actor(database, governance=True, ops=True), grant=uuid4())
    ops = GlobalOperations(database)
    auth = consent(peer)
    ops.issue_grant(
        next_command(operator, 0), replace(auth, expires_at=auth.expires_at - timedelta(days=1))
    )
    with vault(database) as ledger:
        deny(ops, ledger, next_command(operator, 0), Denial.PAUSE, operator.project)
        paused = replace(operator, project_generation=1)
        ops.stop_all(next_command(paused, 0), ledger)
        reopen(database, paused, replace(peer, project_generation=1), 1, ledger)
        with pytest.raises(Rejected, match="gate_closed"):
            ops.current_policy(replace(paused, global_generation=2))


def test_unreconciled_causal_graph_stays_closed(
    database: str, objects: tuple[S3Client, S3Client], tmp_path: Path
) -> None:
    operator = create(database, ops=True).ctx
    reviewer = replace(operator, actor=actor(database, governance=True, ops=True), grant=uuid4())
    ops = GlobalOperations(database)
    auth = consent(reviewer)
    ops.issue_grant(
        next_command(operator, 0), replace(auth, expires_at=auth.expires_at - timedelta(days=1))
    )
    admin, reader = objects
    with vault(database) as ledger, destination(database) as target:
        ops.stop_all(next_command(operator, 0), ledger)
        pair = Pair(tmp_path, uuid4(), Fernet.generate_key())
        pair.backup(database, admin, ledger)
        reopen(database, operator, reviewer, 1, ledger)
        current = replace(operator, global_generation=2)
        revision = PostgresWorkflow(database).revise(
            next_command(current, 0), uuid4(), Revision("new graph")
        )
        ops.stop_all(replace(next_command(current, 2), causation_id=revision), ledger)
        incident = retire(database, ledger)
        with pytest.raises(Rejected, match="causal_state_requires_reconciliation"):
            recover(pair, target, admin, ledger, incident, material_reader=reader)
        with psycopg.connect(target) as db, psycopg.connect(ledger.vault) as journal:
            assert db.execute(
                "SELECT phase,state FROM recovery_control,global_gate"
            ).fetchone() == ("loading", "stopped")
            assert journal.execute("SELECT count(*) FROM deny_vault.activation").fetchone() == (0,)
