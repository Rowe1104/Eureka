"""TC-26/33 use real decision, reservation, signed EVP, PostgreSQL and versioned S3."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from mypy_boto3_s3 import S3Client
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import CommandContext, Consent, Rejected, Scope
from eureka.dare.domain.research import Step
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import _digest
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_methods import PostgresMethods
from eureka.executors import stage_result
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.research_sdk import FrozenMethod, ResearchProtocol, evp

from .authority_support import actor, inspect_as_kernel, next_command
from .test_confirmation import archive
from .test_decisions import discover
from .test_research import setup_case, template
from .test_synthetic_acceptance import Cycle, configure


@pytest.mark.parametrize("scenario", ["revoke", "reuse", "wrong_score", "timeout", "family_budget"])
def test_private_method_lifecycle(
    database: str,
    objects: tuple[S3Client, S3Client],
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, proxy = objects
    release = "mechanism" if scenario == "wrong_score" else "behavior"

    def publish(project: UUID, source: UUID) -> tuple[str, str, int]:
        raw = b'{"control":0,"candidate":1}'
        result = admin.put_object(
            Bucket=MATERIALS,
            Key=f"{project}/{source}",
            Body=raw,
            ContentType="application/json",
            IfNoneMatch="*",
        )
        return result["VersionId"], hashlib.sha256(raw).hexdigest(), len(raw)

    c = setup_case(
        database,
        limit=12,
        public_fields={"control": "integer", "candidate": "integer"},
        public_object=publish,
    )
    ctx = c.ctx
    service = PostgresMethods(database)

    def governor() -> CommandContext:
        subject = actor(database, governance=True)
        grant = Consent(
            uuid4(), subject, 1, (Scope.READ, Scope.POLICY), datetime.now(UTC) + timedelta(hours=1)
        )
        service.issue_grant(next_command(ctx, 0), grant)
        return replace(ctx, actor=subject, grant=grant.id)

    review = governor()
    formal = governor()
    cap = {"method_attempt": 1}
    schema = Draft202012Validator(
        json.loads(Path("docs/standards/contracts/method-strategy.schema.json").read_text("utf8"))
    )
    with psycopg.connect(database, autocommit=True) as db:
        protocol = ResearchProtocol("behavior")
        arc = protocol.archive(ctx.project, archive(b"m" * 32, [uuid4()]))
        approved = configure(db, c, arc)
        db.execute(
            "UPDATE research_template SET task_type='original-confirm' WHERE task_type='confirm'"
        )
        for phase in ("pilot", "formal"):
            tid, _ = template(db, ctx, c.policy, "esim-binary-pair", phase)
            db.execute("UPDATE research_template SET caps=%s WHERE id=%s", (Jsonb(cap), tid))
            db.execute(
                """INSERT INTO decision_template VALUES (%s,%s,false,'{}','{"input":"fixed","grader":"old"}',
                ARRAY['observe','isolated_validation'],true,'material@1','store@1',%s,NULL)""",
                (ctx.project, tid, c.policy),
            )
        db.execute("UPDATE research_pack SET caps=%s", (Jsonb(cap),))
        db.execute("UPDATE decision_policy SET primary_unit='method_attempt'")
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
                starts_at,ends_at,limit_units) VALUES (%s,%s,'resource',%s,'method_attempt',0,%s,'-infinity','infinity',4)""",
            (ctx.project, uuid4(), ctx.project, uuid4()),
        )
        db.execute(
            "INSERT INTO executor_limit VALUES (%s,%s,1,'method_attempt',1)",
            (ctx.project, ctx.grant),
        )
        cycle = Cycle(database, db, c, MaterialStore(proxy, QUARANTINE, MATERIALS))
        cycle.research.create_goal(next_command(ctx, 0), c.goal)
        body = replace(
            protocol.proposal("confirm", c.source),
            requested_tasks=(Step("gap", "confirm", "obs@1", 60, cap),),
        )
        cmd = next_command(ctx, 1)
        event = cycle.research.record_proposal(cmd, c.goal.id, body)
        receipt = cycle.research.proposal_receipt(ctx, event)
        _, gap, status = receipt.steps[0]
        if scenario == "family_budget":
            db.execute(
                """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
                starts_at,ends_at,limit_units) VALUES (%s,%s,'resource',%s,'method_attempt',0,%s,'-infinity','infinity',1)""",
                (ctx.project, uuid4(), receipt.proposal, uuid4()),
            )
        assert status == "missing_template"
        assert db.execute("SELECT count(*) FROM task").fetchone() == (0,)
        method, version = uuid4(), uuid4()
        with pytest.raises(Rejected, match="method_lab_unavailable"):
            service.propose(next_command(ctx, 0), gap, method, version, 1, release)
        db.execute(
            """INSERT INTO method_lab SELECT project_id,%s,phase,id,%s FROM research_template
            WHERE task_type='esim-binary-pair'""",
            (c.goal.id, c.source),
        )
        with pytest.raises(Rejected, match="unknown_private_plan"):
            service.propose(
                next_command(ctx, 0), gap, method, version, 1, "https://example.invalid"
            )
        cmd = next_command(ctx, 0)
        submitted = service.propose(cmd, gap, method, version, 1, release)
        assert service.propose(cmd, gap, method, version, 1, release) == submitted
        with pytest.raises(Rejected, match="version_conflict"):
            service.propose(next_command(ctx, 0), gap, method, uuid4(), 1, release)
        proposal, spec, bundle = db.execute(
            "SELECT proposal,spec,bundle FROM method_candidate"
        ).fetchall()[0]
        schema.validate(proposal)
        schema.validate(spec)
        assert proposal["claim_revision_ref"].endswith(":1") and proposal["source_refs"] == [
            str(c.source)
        ]
        assert spec["primitive_plan_ref"] == bundle["manifest"]["image_sha256"]
        assert db.execute("SELECT count(*) FROM run").fetchone() == (0,)
        with pytest.raises(Rejected, match="independent_method_review"):
            service.decide(next_command(ctx, 1), version, "admit", "self")
        with inspect_as_kernel(database, uuid4()) as other:
            assert other.execute("SELECT * FROM method_candidate").fetchall() == []
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            inspect_as_kernel(database, ctx.project) as kernel,
        ):
            kernel.execute("UPDATE method_candidate SET version=4")
        cmd = next_command(review, 1)
        admitted = service.decide(cmd, version, "admit", "bounded synthetic pilot")
        assert service.decide(cmd, version, "admit", "bounded synthetic pilot") == admitted
        with pytest.raises(Rejected, match="invalid_method_transition"):
            service.decide(next_command(formal, 2), version, "formal", "skip trial")
        basis = db.execute("SELECT intent_id FROM method_compile WHERE stage='trial'").fetchall()[
            0
        ][0]
        run = cycle.start(basis)
        live = next_command(run.ctx, run.ctx.expected_version + 1)
        with pytest.raises(Rejected):
            service.record_trial(next_command(review, 2), version, run.attempt.run)
        if scenario == "timeout":
            monkeypatch.setattr(evp, "WALL_MS", 1)
            for _ in range(2):
                with pytest.raises(Rejected, match="evp_(analyzer_unavailable|limit)"):
                    cycle.execution.execute_private_method(
                        live, run.claim.workflow, run.claim.task, run.attempt
                    )
            assert db.execute(
                "SELECT spent FROM budget_account WHERE unit_ref='method_attempt'"
            ).fetchone() == (1,)
            assert db.execute(
                "SELECT count(*) FROM method_result WHERE output ? 'error'"
            ).fetchone() == (1,)
            service.decide(next_command(review, 2), version, "reject", "trial exceeded deadline")
            return
        ticket = stage_result(
            cycle.execution, live, run.claim.workflow, run.claim.task, run.attempt
        )
        assert cycle.execution.execute_private_method(
            live, run.claim.workflow, run.claim.task, run.attempt
        ) in (6, 8)
        submit = next_command(live, live.expected_version)
        submitted_event = cycle.execution.submit(
            submit,
            run.claim.workflow,
            run.claim.task,
            run.attempt,
            ticket,
        )
        cycle.claims.begin_validation(
            next_command(ctx, live.expected_version + 1), run.claim.workflow, run.claim.task
        )
        cycle.claims.complete_validation(
            next_command(ctx, live.expected_version + 2),
            run.claim.workflow,
            run.claim.task,
            run_id=run.attempt.run,
            passed=True,
            reason="verified staged schema",
            artifacts=(ticket,),
        )
        assert db.execute(
            """SELECT spent,held FROM budget_account WHERE unit_ref='method_attempt'"""
        ).fetchone() == (1, 0)
        current = next_command(review, 2)
        checked = service.record_trial(current, version, run.attempt.run)
        assert checked == service.record_trial(current, version, run.attempt.run)
        state, record = db.execute(
            "SELECT state,record FROM method_history WHERE ordinal=3"
        ).fetchall()[0]
        schema.validate(record)
        assert record["run_refs"] == [str(run.attempt.run)]
        if release == "mechanism":
            assert (state, record["outcome"]) == ("REJECTED", "fail")
            with pytest.raises(Rejected, match="invalid_method_transition"):
                service.decide(
                    next_command(review, 3), version, "pilot", "wrong signed scoring rule"
                )
            return
        assert (state, record["outcome"]) == ("TESTED", "pass")
        service.decide(next_command(review, 3), version, "pilot", "positive and negative matched")
        if scenario == "family_budget":
            cycle.decisions.decide(next_command(ctx, 0))
            assert db.execute("""SELECT scope_ref,spent,limit_units FROM budget_account WHERE unit_ref='method_attempt'
                ORDER BY limit_units""").fetchall() == [
                (receipt.proposal, 1, 1),
                (ctx.project, 1, 4),
            ]
            assert db.execute(
                "SELECT count(*) FROM research_permit WHERE state='ISSUED'"
            ).fetchone() == (0,)
            assert not any(o.resources.claimable for o in cycle.execution.list_tasks(ctx))
            return
        with pytest.raises(Rejected, match="independent_method_review"):
            service.decide(next_command(review, 4), version, "formal", "self review")
        service.decide(next_command(formal, 4), version, "formal", "independent protocol approval")
        assert db.execute("""SELECT i.status FROM method_compile m JOIN research_intent i ON i.id=m.intent_id
            WHERE stage='formal'""").fetchone() == ("freeze_required",)
        with pytest.raises(Rejected, match="freeze_required"):
            service.compile_frozen(next_command(ctx, 5), version, uuid4())
        if scenario == "reuse":
            # Authenticate and charge a new Run before executing the approved plan on issued input.
            reused = cycle.start(
                db.execute("SELECT intent_id FROM method_compile WHERE stage='pilot'").fetchall()[
                    0
                ][0]
            )
            reuse_ctx = next_command(reused.ctx, reused.ctx.expected_version + 1)
            assert (
                cycle.execution.execute_private_method(
                    reuse_ctx, reused.claim.workflow, reused.claim.task, reused.attempt
                )
                == 1
            )
            assert db.execute(
                "SELECT spent FROM budget_account WHERE unit_ref='method_attempt'"
            ).fetchone() == (2,)
            staged = stage_result(
                cycle.execution, reuse_ctx, reused.claim.workflow, reused.claim.task, reused.attempt
            )
            service.decide(
                next_command(review, 5), version, "revoke", "after staging before submit"
            )
            with pytest.raises(Rejected, match="method_not_active"):
                cycle.execution.submit(
                    next_command(reuse_ctx, reuse_ctx.expected_version),
                    reused.claim.workflow,
                    reused.claim.task,
                    reused.attempt,
                    staged,
                )
            assert db.execute(
                "SELECT count(*) FROM artifact_version WHERE producer_run=%s", (reused.attempt.run,)
            ).fetchone() == (0,)
            assert (
                cycle.execution.submit(
                    submit, run.claim.workflow, run.claim.task, run.attempt, ticket
                )
                == submitted_event
            )
            cycle.execution.release(
                next_command(reuse_ctx, reuse_ctx.expected_version),
                reused.claim.workflow,
                reused.claim.task,
                reused.attempt,
            )
            return
        for role, subject in (("approve", formal), ("generate", review)):
            db.execute(
                "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,%s,%s,%s)",
                (ctx.project, subject.actor, subject.grant, role, role + "-team", role + "-impl"),
            )
        frozen = PostgresConfirmation(database, FrozenMethod(ctx.project))
        basis = db.execute("SELECT intent_id FROM method_compile WHERE stage='formal'").fetchall()[
            0
        ][0]
        sid = frozen.freeze(next_command(formal, 0), basis, approved, _digest(arc))
        frozen.allocate(next_command(review, 0), sid)
        compiled = service.compile_frozen(next_command(ctx, 5), version, sid)
        assert cycle.research.proposal_receipt(ctx, compiled).steps[0][2] == "compiled"
        cycle.decisions.decide(next_command(ctx, 0))
        claimant, old_claim = discover(cycle.execution, ctx)
        assert db.execute(
            """SELECT m.stage IN ('pilot','formal') FROM research_permit p JOIN method_compile m
            ON (p.project_id,p.intent_ref)=(m.project_id,m.intent_id) WHERE p.id=%s""",
            (old_claim.permit,),
        ).fetchone() == (True,)
        revoked = service.decide(
            next_command(review, 5), version, "revoke", "withdraw study method"
        )
        assert not cycle.execution.get_task(ctx, old_claim.task).resources.claimable
        with pytest.raises(Rejected):
            cycle.execution.claim(claimant, old_claim)
        assert db.execute("SELECT count(*) FROM run").fetchone() == (1,)
        assert db.execute("SELECT status FROM research_intent WHERE id=%s", (gap,)).fetchone() == (
            "missing_template",
        )
        history = db.execute(
            "SELECT event_id,record FROM method_history WHERE ordinal>=4 ORDER BY ordinal"
        ).fetchall()
        for _, activation in history:
            schema.validate(activation)
        assert [entry["stage"] for _, entry in history] == [
            "pilot",
            "formal",
            "revoked",
        ] and history[-1][0] == revoked
        audited = service.history(review, version)
        service.propose(next_command(ctx, 0), gap, method, uuid4(), 2, "mechanism")
        assert service.history(review, version) == audited
        assert audited["history"][-1]["event"] == revoked and audited["version"] == 1
        with pytest.raises(DBAPIError, match="retain it and forward-fix"):
            command.downgrade(Config("alembic.ini"), "m012_read_snapshots")
