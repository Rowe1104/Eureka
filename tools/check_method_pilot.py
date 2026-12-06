"""Acceptance assertions for check_method_pilot_compose.sh (isolated synthetic roles)."""

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from os import environ
from uuid import UUID, uuid4

import psycopg
from jsonschema import Draft202012Validator

from eureka.dare.domain.authority import Consent, Rejected, Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.domain.research import Proposal, Step
from eureka.dare.method_store import permitted, task_package
from eureka.dare.postgres_methods import PostgresMethods
from eureka.private_config import STUDY_STATE, database
from eureka.private_runtime import Deployment
from eureka.private_study import Study
from eureka.research_sdk.private_method import CONFIGURATION_LAB
from eureka.synthetic_proposer import CONFIGURATION_CAPS, SyntheticProposer


def cli(*args):
    return json.loads(
        subprocess.check_output([sys.executable, "-m", "eureka.private_study", *args])
    )


def denied(reason, command, *args):
    try:
        command(*args)
    except Rejected as exc:
        assert str(exc) == reason, (reason, str(exc))
    else:
        raise AssertionError(f"accepted {reason}")


deployment = Deployment.load()
config = deployment.config
service = PostgresMethods(deployment.connections.pg)
project = config.ref("project")
manager = config.context("manager")

if sys.argv[1] == "roles":
    # The provisioning fixture creates the independent principals only. Their
    # grants and all method state changes go through DARE commands.
    with psycopg.connect(database(environ["POSTGRES_USER"], environ["POSTGRES_PASSWORD"])) as db:
        for name in ("method-admit", "method-review", "method-formal"):
            db.execute(
                "INSERT INTO actor VALUES (%s,%s,'governance',false,false)",
                (config.ref(name), config.ref(name + "/team")),
            )
    for name in ("method-admit", "method-review", "method-formal"):
        ctx = config.context(name)
        service.issue_grant(
            config.context("manager", "fixture grant " + name),
            Consent(ctx.grant, ctx.actor, 1, (Scope.READ, Scope.POLICY), config.expires),
        )
    with psycopg.connect(database(environ["POSTGRES_USER"], environ["POSTGRES_PASSWORD"])) as db:
        for name in ("method-admit", "method-review", "method-formal"):
            ctx = config.context(name)
            db.execute(
                "INSERT INTO publication_human (project_id,actor_id,grant_id) VALUES (%s,%s,%s)",
                (project, ctx.actor, ctx.grant),
            )
    sys.exit()

app = Study(deployment, SyntheticProposer())
report = cli("method-gaps")
assert len(report) == 1 and report[0]["status"] == "missing_method"
gap = report[0]
intent = UUID(gap["intent"])
version = UUID(gap["candidate"]["proposal_ref"])
revoked_version = config.ref(f"study/method-proposal/{intent}/3")


def propose(number=1):
    return cli("method-propose", "--intent", str(intent), "--version", str(number))


def decide(action, ordinal, *, target=version, role="method-admit"):
    ctx = config.context(role, f"fixture {action}/{target}", ordinal)
    return service.decide(ctx, target, action, f"isolated synthetic fixture {action}")


def records():
    with service._authorized(manager, Scope.READ) as (db, _, _):
        return db.execute(
            """SELECT m.stage,mi.version_id,mi.run_id,mr.output,a.id,a.object_version,a.sha256,
                      a.byte_length,a.media_type,a.schema_id,v.id,v.event_id,vr.command_id,
                      r.permit_id,p.decision_ref,p.intent_ref,l.event_id,proposal.received,
                      (SELECT e.causation_id FROM domain_event e WHERE e.id=proposal.received AND e.project_id=p.project_id),
                      (SELECT input_id FROM source_edge WHERE output_id=a.id AND project_id=a.project_id)
               FROM method_invocation mi JOIN method_result mr USING (project_id,run_id)
               JOIN run r ON (r.project_id,r.id)=(mi.project_id,mi.run_id)
               JOIN research_permit p ON (p.project_id,p.id)=(r.project_id,r.permit_id)
               JOIN method_compile m ON (m.project_id,m.intent_id,m.version_id)=(p.project_id,p.intent_ref,mi.version_id)
               JOIN research_intent i ON (i.project_id,i.id)=(p.project_id,p.intent_ref)
               JOIN research_proposal proposal ON (proposal.project_id,proposal.id)=(i.project_id,i.proposal_id)
               JOIN artifact_version a ON (a.project_id,a.producer_run)=(r.project_id,r.id)
               JOIN task_validation v ON (v.project_id,v.run_id)=(r.project_id,r.id) AND v.passed
               JOIN claim_receipt vr ON (vr.project_id,vr.event_id,vr.result_id)=(v.project_id,v.event_id,v.id)
               JOIN budget_ledger l ON (l.project_id,l.run_id)=(r.project_id,r.id) AND l.kind='settle' AND l.amount=1
               JOIN budget_account b ON (b.project_id,b.id)=(l.project_id,l.account_id) AND b.unit_ref='method_attempt'
               WHERE mi.project_id=%s ORDER BY m.stage DESC""",
            (project,),
        ).fetchall()


stage = sys.argv[1]
if stage == "admit":
    candidate = propose()
    assert candidate == propose() and UUID(candidate["version"]) == version
    history = service.history(manager, version)
    schema = Draft202012Validator(json.loads(sys.argv[2]))
    schema.validate(history["proposal"])
    schema.validate(history["spec"])
    assert history["proposal"] == gap["candidate"] and history["plan"]["ref"] == candidate["plan"]
    with service._authorized(manager, Scope.READ) as (db, _, _):
        assert db.execute(
            "SELECT count(*) FROM run WHERE project_id=%s", (project,)
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT count(*) FROM method_compile WHERE project_id=%s", (project,)
        ).fetchone() == (0,)
    denied(
        "method_plan_mismatch",
        service.propose,
        config.context("researcher", "wrong plan"),
        intent,
        UUID(candidate["method"]),
        uuid4(),
        2,
        "behavior",
    )
    denied("forbidden", lambda: decide("admit", 1, role="researcher"))
    denied("scope_denied", lambda: decide("admit", 1, role="approve"))
    denied("version_conflict", lambda: decide("admit", 2))
    # Naming the backing template in a normal proposal cannot bypass approval.
    ctx = config.context("researcher", "fixture direct lab template", gap["workflow_revision"])
    direct = app.record_proposal(
        ctx,
        UUID(gap["goal"]),
        Proposal(
            history["proposal"]["question"],
            (UUID(gap["source_versions"][0]["id"]),),
            (),
            "",
            (Step("unapproved", CONFIGURATION_LAB, "obs@1", 60, CONFIGURATION_CAPS),),
            "direct lab template negative control",
        ),
    )
    assert app.proposal_receipt(ctx, direct).steps[0][2] == "missing_template"
    rejected = UUID(propose(2)["version"])
    refusal = decide("reject", 1, target=rejected)
    assert refusal == decide("reject", 1, target=rejected)
    denied("invalid_method_transition", lambda: decide("admit", 2, target=rejected))
    admitted = decide("admit", 1)
    assert admitted == decide("admit", 1)
elif stage == "approve":
    [(kind, subject, run, output, *_)] = records()
    assert kind == "trial" and subject == version
    assert output == {"checks": {"positive": 1, "negative": -1, "unknown": -1}, "count": 3}
    ctx = config.context("method-review", "fixture review", 2)
    reviewed = service.record_trial(ctx, version, run)
    assert reviewed == service.record_trial(ctx, version, run)
    approved = decide("pilot", 3, role="method-review")
    assert approved == decide("pilot", 3, role="method-review")
    denied("method_pilot_only", lambda: decide("formal", 4, role="method-formal"))
elif stage == "pilot":
    trial, pilot = records()
    assert trial[0] == "trial" and pilot[:2] == ("pilot", version) and pilot[3] == {"count": -1}
elif stage == "admit-revocation":
    assert UUID(propose(3)["version"]) == revoked_version
    decide("admit", 1, target=revoked_version)
elif stage == "revoke":
    ctx = replace(
        config.context("program"), grant=UUID((STUDY_STATE / "study-program.grant").read_text())
    )
    (offer,) = [offer for offer in app.execution.list_tasks(ctx) if offer.claim]
    claim = offer.claim
    attempt = app.execution.claim(
        replace(ctx, command_id=uuid4(), expected_version=offer.row_version), claim
    ).attempt
    live = replace(ctx, expected_version=offer.row_version + 1)
    with service._authorized(manager, Scope.READ) as (db, _, _):
        package = task_package(db, project, claim.task)
        assert package["method"] == str(revoked_version) and permitted(db, project, package)
        assert not permitted(db, project, {**package, "method": str(version)})
        assert not permitted(db, project, {**package, "method_sha256": "0" * 64})
    revoked = decide("revoke", 2, target=revoked_version)
    assert revoked == decide("revoke", 2, target=revoked_version)
    denied(
        "method_not_active",
        app.execution.execute_private_method,
        live,
        claim.workflow,
        claim.task,
        attempt,
    )
    app.execution.release(replace(live, command_id=uuid4()), claim.workflow, claim.task, attempt)
    decide("revoke", 4, role="method-review")
    earlier = decide("pilot", 3, role="method-review")
    history = service.history(manager, version)["history"]
    assert history[-2]["event"] == earlier and history[-1]["state"] == "REVOKED"
elif stage == "evidence":
    trial, pilot = records()
    versions = (version, config.ref(f"study/method-proposal/{intent}/2"), revoked_version)
    histories = [service.history(manager, ref) for ref in versions]
    states = [[entry["state"] for entry in history["history"]] for history in histories]
    assert states == [
        ["PROPOSED", "SANDBOX_READY", "TESTED", "PILOT_APPROVED", "REVOKED"],
        ["PROPOSED", "REJECTED"],
        ["PROPOSED", "SANDBOX_READY", "REVOKED"],
    ]
    for ref in [*gap["source_versions"], gap["observation"]["artifact"]]:
        object_version, raw = app.material("researcher", UUID(ref["id"]))
        assert (object_version, hashlib.sha256(raw.encode()).hexdigest()) == (
            ref["version"],
            ref["sha256"],
        )
    evidence = []
    for row, approval in zip(
        (trial, pilot), (histories[0]["history"][1], histories[0]["history"][3]), strict=True
    ):
        (
            kind,
            ref,
            run,
            result,
            *object_fields,
            validation,
            validation_event,
            validation_command,
            permit,
            decision,
            compiled,
            budget_event,
            received,
            cause,
            source,
        ) = row
        obj = MaterialObject(*object_fields)
        raw = deployment.store.read(project, obj).encode()
        assert (
            json.loads(raw) == {"count": result["count"]}
            and hashlib.sha256(raw).hexdigest() == obj.sha256
        )
        assert cause == approval["event"] and str(source) == gap["source_versions"][0]["id"]
        evidence.append(
            dict(
                stage=kind,
                version=ref,
                run=run,
                result=result,
                artifact=obj.id,
                object_version=obj.version,
                sha256=obj.sha256,
                validation=validation,
                validation_event=validation_event,
                validation_command=validation_command,
                permit=permit,
                decision=decision,
                compiled=compiled,
                received=received,
                approval=cause,
                budget_event=budget_event,
            )
        )
    with service._authorized(manager, Scope.READ) as (db, _, _):
        (spent, held, unknown) = db.execute(
            "SELECT spent,held,unknown_held FROM budget_account WHERE project_id=%s AND unit_ref='method_attempt'",
            (project,),
        ).fetchone()
        assert (spent, held, unknown) == (2, 0, 0)
        counts = db.execute("""SELECT (SELECT count(*) FROM method_invocation), (SELECT count(*) FROM method_result),
            (SELECT count(*) FROM task WHERE formal), (SELECT count(*) FROM frozen_snapshot),
            (SELECT count(*) FROM confirmed_unit), (SELECT count(*) FROM evidence_judgment),
            (SELECT count(*) FROM run), (SELECT count(*) FROM research_permit),
            (SELECT count(*) FROM budget_ledger)""").fetchone()
        assert counts[:8] == (2, 2, 0, 0, 0, 0, 4, 4), counts
        audit = db.execute(
            """SELECT h.version_id,h.ordinal,h.actor_id,a.grant_id,a.command_id,e.id,e.causation_id,e.payload_sha256
            FROM method_history h JOIN domain_event e ON (e.project_id,e.id)=(h.project_id,h.event_id)
            JOIN audit a ON (a.project_id,a.event_id,a.actor_id)=(h.project_id,h.event_id,h.actor_id)
            WHERE h.project_id=%s ORDER BY h.version_id,h.ordinal""",
            (project,),
        ).fetchall()
        assert len(audit) == sum(map(len, states))
        assert all(row[6] == UUID(gap["proposal_event"]) for row in audit if row[1] == 1)
        assert [entry["actor"] for entry in histories[0]["history"]] == [
            config.ref(role)
            for role in (
                "researcher",
                "method-admit",
                "method-review",
                "method-review",
                "method-review",
            )
        ]
    print(
        json.dumps(
            dict(
                gap=gap,
                versions=versions,
                plan=histories[0]["plan"],
                spec=histories[0]["spec"],
                states=states,
                approvals=audit,
                results=evidence,
                counts=counts,
            ),
            default=str,
            sort_keys=True,
        )
    )
else:
    raise ValueError(stage)
