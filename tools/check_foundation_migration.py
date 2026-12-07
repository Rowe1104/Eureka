"""Exercise m018 -> head -> protected downgrade on an empty, dedicated synthetic drill database."""

import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError

from eureka.dare.domain.authority import Consent, Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import Link, Program, ResearchDraft, ResearchUnit
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_bootstrap import bootstrap
from eureka.private_config import Connections, PrivateConfig, database, objects
from eureka.private_study_setup import StudyInput


def expect_refusal(reason: str, action: Callable[[], object]) -> None:
    try:
        action()
    except Rejected as exc:
        if str(exc) == reason:
            return
        raise
    raise ValueError(f"Expected the private command to refuse with {reason}")


def main() -> None:
    if not re.fullmatch(r"wp01_drill_[a-f0-9]{12}", os.environ["POSTGRES_DB"]):
        raise ValueError("Expected an isolated WP-01 migration drill database")
    admin = database(os.environ["POSTGRES_USER"], os.environ["POSTGRES_PASSWORD"])
    with psycopg.connect(admin) as db:
        if db.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public'").fetchone() != (
            0,
        ):
            raise ValueError("The migration drill requires a fresh database")
    cfg = Config("/app/alembic.ini")
    command.upgrade(cfg, "m018_executor_controls")
    project = bootstrap(
        study=StudyInput(
            previous=1,
            current=2,
            previous_score=1,
            current_score=2,
            previous_config="synthetic",
            current_config="synthetic",
        )
    )
    config = PrivateConfig.load()
    goal, source = config.ref("goal"), config.ref("study/source")

    def history() -> tuple[dict[str, object], tuple[str, str]]:
        with psycopg.connect(admin) as db:
            root = db.execute(
                "SELECT to_jsonb(g) FROM research_goal g WHERE (project_id,id)=(%s,%s)",
                (project, goal),
            ).fetchone()
            artifact = db.execute(
                "SELECT object_version,sha256 FROM artifact_version WHERE (project_id,id)=(%s,%s)",
                (project, source),
            ).fetchone()
        if not root or not artifact:
            raise ValueError("Missing historical goal or material")
        with closing(objects()) as s3:
            item = s3.get_object(Bucket=MATERIALS, Key=f"{project}/{source}", VersionId=artifact[0])
            with closing(item["Body"]) as body:
                digest = hashlib.sha256(body.read()).hexdigest()
        if (item["VersionId"], digest) != artifact:
            raise ValueError("Historical S3 version or bytes changed")
        return root[0], (artifact[0], artifact[1])

    old = history()
    command.upgrade(cfg, "head")
    if history() != old:
        raise ValueError("Historical goal or artifact changed on upgrade")
    with psycopg.connect(admin) as db:
        if db.execute("SELECT count(*) FROM research_version").fetchone() != (0,):
            raise ValueError("Upgrade invented research versions")
    # An empty m019 history can be downgraded and re-upgraded with the original Goal intact.
    command.downgrade(cfg, "m018_executor_controls")
    if history() != old:
        raise ValueError("Empty downgrade lost historical data")
    command.upgrade(cfg, "head")
    with closing(objects()) as s3:
        store = PostgresResearchFoundation(
            Connections.runtime(config).pg, MaterialStore(s3, QUARANTINE, MATERIALS)
        )
        ctx = config.context("manager", "migration drill create program")
        draft = ResearchDraft(
            goal_ref=goal,
            record_id=goal,
            source_refs=(source,),
            payload=Program(category="primary", scope="synthetic upgrade drill", account_refs=()),
        )
        version = store.record_research_version(ctx, draft)

        def saved() -> tuple[list[str], dict[str, object], dict[str, object]]:
            with psycopg.connect(admin) as db:
                rev = db.execute("SELECT version_num FROM alembic_version").fetchall()
                row = db.execute(
                    "SELECT to_jsonb(v) FROM research_version v WHERE project_id=%s AND version_ref=%s",
                    (project, version),
                ).fetchone()
                receipt = db.execute(
                    "SELECT to_jsonb(c) FROM research_command c WHERE project_id=%s AND command_id=%s",
                    (project, ctx.command_id),
                ).fetchone()
            if not row or not receipt:
                raise ValueError("Missing version or command receipt")
            return [head for (head,) in rev], row[0], receipt[0]

        before = saved()
        try:
            command.downgrade(cfg, "m018_executor_controls")
        except DBAPIError as exc:
            if "research foundation history exists" not in str(exc.orig):
                raise
        else:
            raise ValueError("Downgrade discarded a populated research history")
        command.upgrade(cfg, "head")
        if (
            saved() != before
            or history() != old
            or store.record_research_version(ctx, draft) != version
        ):
            raise ValueError("Recovery changed data, the migration head or command replay")
        expires = datetime.now(UTC) + timedelta(seconds=5)
        temporary = replace(config.context("manager", "temporary grant probe"), grant=uuid4())
        store.issue_grant(
            config.context("manager", "issue temporary grant"),
            Consent(temporary.grant, temporary.actor, 1, (Scope.READ, Scope.ADMIN), expires),
        )
        unit = ResearchDraft(
            goal_ref=goal,
            record_id=config.ref("drill/question"),
            source_refs=(source,),
            links=(Link(role="program", version_ref=version),),
            payload=ResearchUnit(question="Does order matter?", phenomenon="Synthetic count"),
        )
        store.current_policy(temporary)
        store.record_research_version(temporary, unit)
        time.sleep(max(0.0, (expires - datetime.now(UTC)).total_seconds()) + 0.2)
        expect_refusal("forbidden", lambda: store.current_policy(temporary))
        expect_refusal("forbidden", lambda: store.record_research_version(temporary, unit))

        withdrawal = config.context("manager", "withdraw drill program")
        reason = "Synthetic migration drill is complete"
        receipt = store.retract_research_version(withdrawal, version, reason)
        if store.retract_research_version(withdrawal, version, reason) != receipt:
            raise ValueError("Withdrawal replay changed its identity")
        expect_refusal(
            "withdrawn_reference",
            lambda: store.record_research_version(
                config.context("manager", "reference withdrawn program"), unit
            ),
        )
        with psycopg.connect(admin) as db:
            counts = db.execute(
                """SELECT (SELECT count(*) FROM research_version WHERE project_id=%s),
                (SELECT count(*) FROM research_append WHERE project_id=%s AND operation='withdraw')""",
                (project, project),
            ).fetchone()
        if counts != (2, 1):
            raise ValueError("Refusal or replay changed the version or withdrawal count")
    print(
        json.dumps(
            {
                "old_head": "m018_executor_controls",
                "restored_heads": before[0],
                "project_id": str(project),
                "retained_version": str(version),
                "retained_source_sha256": old[1][1],
                "empty_downgrade": "PASS",
                "populated_downgrade_refused": "PASS",
                "replay_after_recovery": "PASS",
                "expired_grant_reads_and_writes_refused": "PASS",
                "withdrawal_replay_and_dependent_refusal": "PASS",
            }
        )
    )


if __name__ == "__main__":
    main()
