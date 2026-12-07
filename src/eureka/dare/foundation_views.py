"""Staff-only research navigation. Rebuild the authorized projection on every page."""

from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

from eureka.dare.arp_access import Fields
from eureka.dare.arp_tasks import page
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.foundation_refs import ancestors, readable


def foundation_page(
    db: Connection,
    ctx: CommandContext,
    goal: UUID | None,
    query: Fields,
    partition: str,
    secret: str,
    budget_scopes: frozenset[UUID] | None,
) -> Fields:
    roots = db.execute(
        """SELECT g.id,g.question,array_agg(DISTINCT w.source_id) FROM research_goal g
        JOIN planned_window w ON (w.project_id,w.goal_id)=(g.project_id,g.id)
        WHERE g.project_id=%s AND (%s::uuid IS NULL OR g.id=%s)
        GROUP BY g.id,g.question ORDER BY g.id""",
        (ctx.project, goal, goal),
    ).fetchall()
    visible = [
        (ref, title)
        for ref, title, sources in roots
        if any(readable(db, ctx, [s]) for s in sources)
    ]
    items: list[Fields] = []
    if goal is None:
        for ref, title in visible:
            program = None
            for (version,) in db.execute(
                """SELECT version_ref FROM research_version WHERE
                (project_id,goal_ref)=(%s,%s) AND kind='program' ORDER BY revision DESC""",
                (ctx.project, ref),
            ):
                withdrawn, ids = ancestors(db, ctx.project, version)
                if not withdrawn and readable(db, ctx, ids):
                    program = str(version)
                    break
            items.append(dict(goal_ref=str(ref), title=title, program_version_ref=program))
        result = page(items, query, partition, secret)
        return dict(
            project_id=str(ctx.project),
            items=result["items"],
            next_cursor=result.get("next_cursor"),
        )
    if not visible:
        raise Rejected("not_found")
    versions: set[UUID] = set()
    with db.cursor(row_factory=dict_row) as cur:
        records = cur.execute(
            """SELECT project_id,goal_ref,kind,record_id,version_ref,revision,
            schema_version,sha256,actor_ref,recorded_at,source_refs,payload,links FROM research_version
            WHERE (project_id,goal_ref)=(%s,%s) AND NOT (payload ? 'bounded_practice')
            ORDER BY recorded_at,version_ref""",
            (ctx.project, goal),
        ).fetchall()
        for row in records:
            ref = row["version_ref"]
            withdrawn, ids = ancestors(db, ctx.project, ref)
            if not readable(db, ctx, ids):
                continue
            if row["payload"].get("bounded_study") and budget_scopes is not None:
                # The C1 meter spans the whole rehearsal. Scoped budget readers cannot read it.
                row["payload"] = {k: v for k, v in row["payload"].items() if k != "bounded_study"}
                row["redacted_fields"] = ["bounded_study"]
            if row["kind"] == "program" and budget_scopes is not None:
                permitted = {
                    str(account)
                    for (account,) in db.execute(
                        "SELECT id FROM budget_account WHERE project_id=%s AND scope_ref=ANY(%s)",
                        (ctx.project, list(budget_scopes)),
                    )
                }
                accounts = row["payload"]["account_refs"]
                shown = [a for a in accounts if a in permitted]
                if shown != accounts:
                    row["payload"] = {**row["payload"], "account_refs": shown}
                    row["redacted_fields"] = ["account_refs"]
            if row["kind"] == "research_finding":
                release = row["payload"]["publication_ref"]
                status = (
                    db.execute(
                        """SELECT CASE
                    WHEN EXISTS(SELECT FROM publication_withdrawal w WHERE (w.project_id,w.review_id)=(p.project_id,p.review_id)) THEN 'WITHDRAWN'
                    WHEN EXISTS(SELECT FROM publication_release n WHERE (n.project_id,n.replaces)=(p.project_id,p.id)) THEN 'SUPERSEDED'
                    WHEN EXISTS(SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(p.project_id,p.judgment_id)) THEN 'needs_review'
                    ELSE 'PUBLISHED' END FROM publication_release p WHERE (p.project_id,p.id)=(%s,%s)""",
                        (ctx.project, release),
                    ).fetchone()
                    if release
                    else None
                )
                row["publication_state"] = status[0] if status else "private"
            versions.add(ref)
            items.append(
                {
                    "record": {
                        **row,
                        **{
                            k: str(row[k])
                            for k in (
                                "project_id",
                                "goal_ref",
                                "record_id",
                                "version_ref",
                                "actor_ref",
                            )
                        },
                        "recorded_at": row["recorded_at"].isoformat(),
                        "withdrawn": withdrawn,
                    }
                }
            )
        rows = cur.execute(
            """SELECT version_ref AS manifest_version_ref,receipt_ref,sequence,recorded_at,payload,source_refs
            FROM research_append WHERE project_id=%s AND version_ref=ANY(%s) AND operation='receipt'
            ORDER BY recorded_at,receipt_ref""",
            (ctx.project, list(versions)),
        ).fetchall()
        for row in rows:
            if readable(db, ctx, [UUID(s["id"]) for s in row["source_refs"]]):
                items.append(
                    {
                        "receipt": {
                            **row,
                            "manifest_version_ref": str(row["manifest_version_ref"]),
                            "receipt_ref": str(row["receipt_ref"]),
                            "recorded_at": row["recorded_at"].isoformat(),
                        }
                    }
                )
    result = page(items, query, partition + str(goal), secret)
    return dict(
        project_id=str(ctx.project),
        goal_ref=str(goal),
        title=visible[0][1],
        records=[i["record"] for i in result["items"] if "record" in i],
        receipts=[i["receipt"] for i in result["items"] if "receipt" in i],
        next_cursor=result.get("next_cursor"),
    )
