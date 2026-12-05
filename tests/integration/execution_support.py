"""Isolated, admin-owned inputs for the private claim transaction."""

from dataclasses import replace
from uuid import UUID, uuid4

import psycopg
from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext
from eureka.dare.domain.decision import Candidate, choose
from eureka.dare.domain.execution import Claim
from eureka.dare.domain.workflow import NewNode, Revision
from eureka.dare.postgres import _digest
from eureka.dare.postgres_decision_pool import read_pool
from eureka.dare.postgres_workflow import PostgresWorkflow

from .authority_support import next_command

COST, ACTIONS, TIME, PROJECT_SLOT, ACTOR_SLOT, DOMAIN_SLOT = (UUID(int=i) for i in range(1, 7))
DOMAIN = UUID(int=7)


def prepare_cap(
    db: Connection, project: UUID, claim: Claim, actor: UUID, max_actions: int = 4
) -> UUID:
    cap = uuid4()
    with db.transaction():
        for account, kind, scope, unit, currency, precision in (
            (COST, "resource", project, "USD.cent", "USD", 2),
            (ACTIONS, "resource", project, "action", None, 0),
            (TIME, "resource", project, "second", None, 0),
            (PROJECT_SLOT, "project_slot", project, "slot", None, 0),
            (ACTOR_SLOT, "actor_slot", actor, "slot", None, 0),
            (DOMAIN_SLOT, "domain_slot", DOMAIN, "slot", None, 0),
        ):
            db.execute(
                """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,currency,
                   precision_digits,window_ref,starts_at,ends_at,limit_units)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'-infinity','infinity',100)
                   ON CONFLICT (project_id,id) DO NOTHING""",
                (project, account, kind, scope, unit, currency, precision, uuid4()),
            )
        db.execute(
            "INSERT INTO cost_cap(project_id,id,task_id,policy_id,domain_ref) VALUES (%s,%s,%s,%s,%s)",
            (project, cap, claim.task, claim.policy, DOMAIN),
        )
        for account, maximum in ((COST, 9), (ACTIONS, max_actions), (TIME, 17)):
            db.execute(
                "INSERT INTO cost_bound VALUES (%s,%s,%s,%s)", (project, cap, account, maximum)
            )
    return cap


def stage_decision(
    db: Connection, ctx: CommandContext, claim: Claim, intent: UUID, cap: UUID
) -> UUID:
    """Supply the upstream decision input in legacy S1 component tests only."""
    db.execute(
        "INSERT INTO research_decision_head(project_id) VALUES (%s) ON CONFLICT DO NOTHING",
        (ctx.project,),
    )
    db.execute(
        """INSERT INTO decision_policy VALUES (%s,%s,%s,1,ARRAY['followup','challenge','new_direction'],
        'action',4,5,60,60) ON CONFLICT DO NOTHING""",
        (ctx.project, uuid4(), claim.policy),
    )
    pool = read_pool(db, ctx, claim.policy)
    digest = _digest(pool.snapshot)
    event, entered = db.execute(
        """SELECT id,occurred_at FROM domain_event WHERE project_id=%s AND aggregate_id=%s
        AND event_type='Task.Ready' ORDER BY aggregate_version DESC LIMIT 1""",
        (ctx.project, claim.task),
    ).fetchall()[0]
    maximum = db.execute(
        "SELECT maximum FROM cost_bound WHERE project_id=%s AND cap_id=%s AND account_id=%s",
        (ctx.project, cap, ACTIONS),
    ).fetchall()[0][0]
    pool.snapshot["candidates"] = [
        Candidate(
            intent=str(intent),
            entered=entered.isoformat(),
            lane="followup",
            actions=[],
            gap="unknown",
            urgency="unknown",
            cost=maximum,
            blocked=None,
            facts={"task": str(claim.task), "cap": str(cap), "source": str(event)},
        )
    ]
    decision = uuid4()
    db.execute(
        "UPDATE research_decision_head SET version=version+1 WHERE project_id=%s", (ctx.project,)
    )
    db.execute(
        "INSERT INTO decision_round VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1)",
        (
            ctx.project,
            decision,
            pool.version + 1,
            pool.snapshot["strategy"],
            event,
            Jsonb(pool.snapshot),
            Jsonb(choose(pool.snapshot)),
            digest,
            claim.permit,
        ),
    )
    return decision


def refresh_permit(db: Connection, ctx: CommandContext, old: Claim) -> Claim:
    """Re-select after a real event changes the S1 component fixture's source watermark."""
    claim = replace(old, permit=uuid4())
    with db.transaction():
        intent, cap, version = db.execute(
            """UPDATE research_permit SET state='SUPERSEDED',version=version+1
               WHERE project_id=%s AND id=%s AND state='ISSUED'
               RETURNING intent_ref,cost_cap_ref,task_version""",
            (ctx.project, old.permit),
        ).fetchall()[0]
        decision = stage_decision(db, ctx, claim, intent, cap)
        db.execute(
            """INSERT INTO research_permit(project_id,id,task_id,decision_ref,intent_ref,cost_cap_ref,
               global_generation,project_generation,policy_id,task_version,version,expires_at,state)
               SELECT project_id,%s,task_id,%s,intent_ref,cost_cap_ref,global_generation,project_generation,
               policy_id,%s,1,expires_at,'ISSUED' FROM research_permit WHERE project_id=%s AND id=%s""",
            (claim.permit, decision, version, ctx.project, old.permit),
        )
    return claim


def issue(
    db: Connection, ctx: CommandContext, claim: Claim, version: int, max_actions: int = 4
) -> None:
    project = ctx.project
    cap = prepare_cap(db, project, claim, ctx.actor, max_actions)
    # The frozen package/schema and the grant's signed material consent are
    # trusted fixture inputs until their owning producer commands are wired.
    db.execute(
        """INSERT INTO material_schema VALUES (%s,%s,'structured_observation','{"count":"integer"}')
           ON CONFLICT DO NOTHING""",
        (project, claim.policy),
    )
    db.execute(
        """INSERT INTO task_material VALUES (%s,%s,'material@1','store@1','public_inputs',%s)
           ON CONFLICT DO NOTHING""",
        (project, claim.task, claim.policy),
    )
    db.execute(
        """INSERT INTO grant_material VALUES (%s,%s,%s,'material@1','store@1','public_inputs',
           ARRAY['structured_observation'],8192) ON CONFLICT DO NOTHING""",
        (project, ctx.grant, ctx.consent_version),
    )
    intent = uuid4()
    with db.transaction():
        decision = stage_decision(db, ctx, claim, intent, cap)
        db.execute(
            """INSERT INTO research_permit(project_id,id,task_id,decision_ref,intent_ref,cost_cap_ref,
            global_generation,project_generation,policy_id,task_version,version,expires_at,state)
            VALUES (%s,%s,%s,%s,%s,%s,0,0,%s,%s,1,clock_timestamp()+interval '1 hour','ISSUED')""",
            (project, claim.permit, claim.task, decision, intent, cap, claim.policy, version),
        )


def state(db: Connection) -> tuple[object, ...]:
    counts = []
    for table in (
        "lease",
        "run",
        "receipt",
        "domain_event",
        "outbox",
        "audit",
        "budget_ledger",
        "reservation",
    ):
        (count,) = db.execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
        ).fetchall()[0]
        counts.append(count)
    return (
        db.execute("SELECT state,row_version,generation FROM task ORDER BY id").fetchall(),
        db.execute("SELECT state,version,consumed_run FROM research_permit ORDER BY id").fetchall(),
        *counts,
        db.execute(
            "SELECT id,spent,held,unknown_held,version FROM budget_account ORDER BY id"
        ).fetchall(),
    )


def stage_ready(
    database: str, ctx: CommandContext, *, max_actions: int = 4
) -> tuple[CommandContext, Claim]:
    service = PostgresWorkflow(database)
    workflow = uuid4()
    node = NewNode(uuid4(), uuid4(), "a" * 64)
    service.revise(next_command(ctx, 0), workflow, Revision("root"))
    service.revise(next_command(ctx, 1), workflow, Revision("fixture task", (node,)))
    service.evaluate_task(next_command(ctx, 1), workflow, node.task)
    claim = Claim(workflow, node.task, service.current_policy(ctx), uuid4(), 1)
    with psycopg.connect(database) as db:
        issue(db, ctx, claim, 2, max_actions)
        # Only the isolated migration administrator can stage these future inputs.
        db.execute(
            "UPDATE grant_record SET scopes=array_append(scopes,'tasks:work'),claim_limit=2 WHERE id=%s",
            (ctx.grant,),
        )
    return next_command(ctx, 2), claim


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
