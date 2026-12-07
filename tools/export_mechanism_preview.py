"""Export the isolated WP-03 Preview's persisted research versions and pinned material."""

import argparse
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from psycopg.rows import dict_row

from eureka.dare.domain.authority import Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.foundation_refs import ancestors, checked_sources, require_visible_goal
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.private_runtime import Deployment, PreviewBuild


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate")
    parser.add_argument("--restored", action="store_true")
    args = parser.parse_args()
    stamp = PreviewBuild.model_validate_json(Path("/run/eureka-preview/build.json").read_bytes())
    if (
        os.environ.get("EUREKA_PRIVATE_PREVIEW") != "1"
        or stamp.work_package != "WP-03"
        or stamp.freshness != ("stale" if args.restored else "current")
        or stamp.tested_candidate_sha != args.candidate
    ):
        raise ValueError("Expected the selected WP-03 synthetic Preview")
    host = Deployment.load()
    ctx = host.config.context("staff")
    if ctx.project != args.project:
        raise ValueError("Selected project differs from the Preview project")
    goal = host.config.ref("goal")
    foundation = PostgresResearchFoundation(host.connections.pg, host.store)
    # Authenticate the Studio staff and use its separate project-local result-material grant.
    with foundation._authorized(ctx, Scope.RESEARCH_READ):
        pass
    ctx = replace(ctx, grant=host.config.ref("wp03/results-reader"))
    with foundation._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
        require_visible_goal(db, ctx, goal)
        ((ref, title),) = db.execute(
            "SELECT id,question FROM research_goal WHERE project_id=%s", (ctx.project,)
        ).fetchall()
        if ref != goal:
            raise ValueError("Unexpected synthetic goal")
        with db.cursor(row_factory=dict_row) as cur:
            records = cur.execute(
                """SELECT * FROM research_version WHERE (project_id,goal_ref)=(%s,%s)
                ORDER BY recorded_at,version_ref""",
                (ctx.project, goal),
            ).fetchall()
            receipts = cur.execute(
                """SELECT a.version_ref AS manifest_version_ref,a.receipt_ref,a.sequence,
                a.recorded_at,a.payload,a.source_refs FROM research_append a
                JOIN research_version v USING(project_id,version_ref)
                WHERE (v.project_id,v.goal_ref)=(%s,%s) AND a.operation='receipt'
                ORDER BY a.recorded_at,a.receipt_ref""",
                (ctx.project, goal),
            ).fetchall()
        pins = {}
        for row in records:
            row["withdrawn"], sources = ancestors(db, ctx.project, row["version_ref"])
            checked_sources(db, ctx, sources)
            if row["kind"] == "research_finding":
                if row["payload"]["publication_ref"] is not None:
                    raise ValueError("Expected a private synthetic finding")
                row["publication_state"] = "private"
        for row in records + receipts:
            row["recorded_at"] = row["recorded_at"].isoformat()
            for pin in row["source_refs"]:
                if pins.setdefault(pin["id"], pin) != pin:
                    raise ValueError("Conflicting source metadata for the same version")
        material_ids = [UUID(key) for key in sorted(pins)]
        if checked_sources(db, ctx, material_ids) != [pins[str(key)] for key in material_ids]:
            raise ValueError("Persisted sources differ from the authorized registry")
        objects = [
            MaterialObject(*row)
            for row in db.execute(
                """SELECT a.id,coalesce(ro.physical_version,a.object_version),a.sha256,
                a.byte_length,a.media_type,a.schema_id FROM artifact_version a
                LEFT JOIN restored_object ro ON (ro.project_id,ro.id)=(a.project_id,a.id)
                WHERE a.project_id=%s AND a.id=ANY(%s) ORDER BY a.id""",
                (ctx.project, material_ids),
            )
        ]
    materials = []
    for obj in objects:
        data = host.store.read(ctx.project, obj).encode()
        if hashlib.sha256(data).hexdigest() != obj.sha256 or len(data) != obj.length:
            raise ValueError("Stored material bytes differ from the frozen version")
        materials.append({**pins[str(obj.id)], "bytes": len(data)})
    program = max(
        (r for r in records if r["kind"] == "program" and not r["withdrawn"]),
        key=lambda r: r["revision"],
        default=None,
    )
    item = {
        "goal_ref": goal,
        "title": title,
        "program_version_ref": program["version_ref"] if program else None,
    }
    print(
        json.dumps(
            {
                "project_id": ctx.project,
                "tested_candidate_sha": args.candidate,
                "goals": [{"item": item, "records": records, "receipts": receipts}],
                "materials": materials,
            },
            default=str,
        )
    )


if __name__ == "__main__":
    main()
