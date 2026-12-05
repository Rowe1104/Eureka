"""Isolated, admin-owned inputs for the private claim transaction."""

from uuid import UUID, uuid4

import psycopg
from psycopg import Connection, sql

from eureka.dare.domain.authority import CommandContext
from eureka.dare.domain.execution import Claim
from eureka.dare.domain.workflow import NewNode, Revision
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
    db.execute(
        """INSERT INTO research_permit(project_id,id,task_id,decision_ref,intent_ref,cost_cap_ref,
            global_generation,project_generation,policy_id,task_version,version,expires_at,state)
            VALUES (%s,%s,%s,%s,%s,%s,0,0,%s,%s,1,clock_timestamp()+interval '1 hour','ISSUED')""",
        (project, claim.permit, claim.task, uuid4(), uuid4(), cap, claim.policy, version),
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
