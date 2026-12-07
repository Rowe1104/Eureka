"""Read the selected WP-02 synthetic project's PostgreSQL rows and pinned S3 observation."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID

from psycopg.rows import dict_row

from eureka.dare.domain.authority import Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.foundation_refs import checked_sources
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.private_runtime import Deployment, PreviewBuild

# Public paired observations used by the verified Preview's normal bootstrap.
OBSERVATION = {
    "previous": 1,
    "current": 2,
    "previous_score": 2,
    "current_score": 4,
    "previous_config": "synthetic",
    "current_config": "synthetic",
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate")
    parser.add_argument(
        "--restored",
        action="store_true",
        help="Read the explicitly selected historical slot after rollback",
    )
    args = parser.parse_args()
    stamp = PreviewBuild.model_validate_json(Path("/run/eureka-preview/build.json").read_bytes())
    if (
        os.environ.get("EUREKA_PRIVATE_PREVIEW") != "1"
        or stamp.work_package != "WP-02"
        or stamp.freshness != ("stale" if args.restored else "current")
        or stamp.tested_candidate_sha != args.candidate
    ):
        raise ValueError("Expected the selected verified WP-02 synthetic Preview")
    host = Deployment.load()
    config = host.config
    ctx = config.context("staff")
    if ctx.project != args.project:
        raise ValueError("Expected the selected Preview project")
    goal, source = config.ref("goal"), config.ref("study/source")
    foundation = PostgresResearchFoundation(host.connections.pg, host.store)
    with foundation._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
        (pin,) = checked_sources(db, ctx, [source])
        if pin["visibility"] != "public":
            raise ValueError("Expected public synthetic observation")
        (material,) = db.execute(
            """SELECT id,object_version,sha256,byte_length,media_type,schema_id
            FROM artifact_version WHERE (project_id,id)=(%s,%s)""",
            (ctx.project, source),
        ).fetchall()
        (root,) = db.execute(
            "SELECT id,question,created_event FROM research_goal WHERE project_id=%s",
            (ctx.project,),
        ).fetchall()
        if root[0] != goal:
            raise ValueError("Expected the isolated synthetic goal")
        with db.cursor(row_factory=dict_row) as cur:
            records = cur.execute(
                """SELECT v.*, EXISTS(SELECT FROM publication_blocked b
                WHERE (b.project_id,b.id)=(v.project_id,v.version_ref)) AS withdrawn
                FROM research_version v WHERE v.project_id=%s ORDER BY recorded_at,version_ref""",
                (ctx.project,),
            ).fetchall()
        if db.execute(
            "SELECT 1 FROM research_append WHERE project_id=%s LIMIT 1", (ctx.project,)
        ).fetchone():
            raise ValueError("Unexpected append in the isolated discovery run")
        for row in records:
            expected_sources = [pin]
            if row["kind"] == "program" and "goal_event_ref" in row["payload"]:
                if row["payload"]["goal_event_ref"] != str(root[2]):
                    raise ValueError("Program refers to a different goal creation event")
                expected_sources = []
            if row["goal_ref"] != goal or row["source_refs"] != expected_sources:
                raise ValueError("Unexpected goal or source versions in discovery fixture")
            row["recorded_at"] = row["recorded_at"].isoformat()
    obj = MaterialObject(*material)
    data = host.store.read(ctx.project, obj).encode()
    if (
        json.loads(data) != OBSERVATION
        or pin["version"] != obj.version
        or pin["sha256"] != hashlib.sha256(data).hexdigest()
    ):
        raise ValueError("Pinned S3 bytes differ from the public observation or registry")
    (program,) = [r for r in records if r["kind"] == "program"]
    item = {"goal_ref": goal, "title": root[1], "program_version_ref": program["version_ref"]}
    print(
        json.dumps(
            {
                "project_id": ctx.project,
                "tested_candidate_sha": args.candidate,
                "goals": [{"item": item, "records": records, "receipts": []}],
                "observation": {**pin, "bytes": len(data)},
            },
            default=str,
        )
    )


if __name__ == "__main__":
    main()
