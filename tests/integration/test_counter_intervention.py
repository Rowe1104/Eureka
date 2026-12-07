"""Full synthetic discovery, two leased executors, independent EVP and immutable PG/S3 replay."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy.exc import ProgrammingError

from eureka import private_foundation_assets as assets
from eureka import private_study_setup
from eureka.counter_experiment import CounterProgram
from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_events import worker_role
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_bootstrap import install_project, source_version
from eureka.private_config import PrivateConfig
from eureka.private_mechanism import CounterStudy
from eureka.private_study_setup import StudyInput
from eureka.recovery import scanner_role
from eureka.research_reads import ResearchReads

from .test_research_reads import credential


@pytest.mark.parametrize(
    "scenario", ["complete", "short_budget", "lost_delivery", "executor_failure"]
)
def test_counter_intervention(
    scenario: str,
    postgres: str,
    objects: tuple[S3Client, S3Client],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    name = "preview_" + uuid4().hex[:12]
    dsn = make_conninfo(postgres, dbname=name)
    with psycopg.connect(postgres, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        oid = admin.execute("SELECT oid FROM pg_database WHERE datname=%s", (name,)).fetchall()[0][
            0
        ]
        try:
            monkeypatch.setenv("POSTGRES_DB", name)
            monkeypatch.setenv("EUREKA_PRIVATE_PREVIEW", "1")
            monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
            command.upgrade(Config("alembic.ini"), "head")
            if scenario == "complete":
                command.downgrade(Config("alembic.ini"), "m020_discovery_sources")
                command.upgrade(Config("alembic.ini"), "head")
            now = datetime.now(UTC)
            facts = dict(
                pr=1,
                work_package="WP-03",
                data_type="synthetic",
                source_head_sha="a" * 40,
                base_sha="b" * 40,
                tested_candidate_sha="c" * 40,
                runtime_image="sha256:" + "a" * 64,
                web_image="sha256:" + "b" * 64,
                freshness="current",
                updated_at=now.isoformat(),
            )
            build = tmp_path / "build.json"
            build.write_text(json.dumps(facts))
            monkeypatch.setattr(assets, "BUILD_FILE", build)
            with psycopg.connect(dsn) as db:
                lineage = db.execute("SELECT lineage FROM recovery_control").fetchall()[0][0]
                c = PrivateConfig.model_validate(
                    dict(
                        version=1,
                        lineage=lineage,
                        created=now,
                        expires=now + timedelta(hours=1),
                        **{
                            k: uuid4().hex
                            for k in (
                                "api_password",
                                "vault_password",
                                "vault_key",
                                "arp_key",
                                "evidence_key",
                                "owner_token",
                                "staff_token",
                                "browser_code",
                            )
                        },
                    )
                )
                obs = StudyInput(
                    previous=1,
                    current=2,
                    previous_score=2,
                    current_score=4,
                    previous_config="synthetic",
                    current_config="synthetic",
                )
                install_project(
                    db,
                    c,
                    source_version(c),
                    obs,
                    149 if scenario == "short_budget" else 300,
                    False,
                    False,
                    mechanism=True,
                )
                assets.install_preview_code(db, c, mechanism=True)
            host = CounterStudy(dsn, MaterialStore(objects[1], QUARANTINE, MATERIALS), c)
            if scenario == "short_budget":
                with pytest.raises(Rejected, match="counter_waiting_for_permit"):
                    host.run()
                with psycopg.connect(dsn) as db:
                    assert db.execute("SELECT count(*) FROM counter_measurement").fetchone() == (0,)
                    assert db.execute("SELECT count(*) FROM research_append").fetchone() == (0,)
                    assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
                return
            if scenario == "executor_failure":

                def fail(*args: object, **kwargs: object) -> bytes:
                    raise Rejected("counter_executor_unavailable")

                with monkeypatch.context() as failed:
                    failed.setattr(CounterProgram, "execute", fail)
                    stopped = host.run()
                assert stopped["verdict"] == "inconclusive" and host.run() == stopped
                with psycopg.connect(dsn) as db:
                    assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (1,)
                    assert db.execute("SELECT count(*) FROM counter_measurement").fetchone() == (0,)
                    assert db.execute("SELECT count(*) FROM research_append").fetchone() == (2,)
                    assert (
                        db.execute(
                            "SELECT sum(unknown_held) FROM reservation WHERE closed"
                        ).fetchall()[0][0]
                        > 0
                    )
                return
            if scenario == "lost_delivery":

                def interrupted(*args: object, **kwargs: object) -> UUID:
                    raise OSError("injected transport interruption")

                with monkeypatch.context() as pause:
                    pause.setattr(host.execution, "init_upload", interrupted)
                    with pytest.raises(OSError, match="transport interruption"):
                        host.run()
                with psycopg.connect(dsn) as db:
                    assert db.execute("SELECT count(*) FROM counter_measurement").fetchone() == (1,)
                    assert db.execute("SELECT count(*) FROM research_append").fetchone() == (0,)
            first = host.run()
            assert first["verdict"] == "support"
            assert host.run(UUID(str(first["context_ref"]))) == first
            token = uuid4().hex
            staff = c.context("staff")
            other_token = uuid4().hex
            reads = ResearchReads(
                dsn,
                staff.project,
                uuid4().hex,
                (
                    credential(staff, token, (Scope.RESEARCH_READ,)),
                    credential(c.context("researcher"), other_token, (Scope.RESEARCH_READ,)),
                ),
            )

            def results(bearer: str = token) -> list[object]:
                rows: list[object] = []
                cursor = ""
                while True:
                    page = reads.research_foundation(bearer, cursor, c.ref("goal"))
                    rows.extend(page["receipts"])
                    if not page["next_cursor"]:
                        return rows
                    cursor = page["next_cursor"]

            assert not results()
            reads.result_materials = (staff.actor, c.ref("wp03/results-reader"))
            assert len(results()) == 2
            assert not results(other_token)
            with psycopg.connect(dsn) as db:
                assert db.execute(
                    "SELECT actor_ref FROM research_version WHERE version_ref=%s",
                    (UUID(str(first["finding_ref"])),),
                ).fetchone() == (c.ref("counter-reviewer"),)
            if scenario == "complete":
                with pytest.raises(ProgrammingError, match="Counter measurement history exists"):
                    command.downgrade(Config("alembic.ini"), "m020_discovery_sources")

            with pytest.raises(Rejected):
                reads.research_foundation(token, "", uuid4())

            with psycopg.connect(dsn) as db:
                rows = db.execute("""SELECT c.cohort,c.calls,c.visits,l.actor_id FROM counter_measurement c
                    JOIN run r ON (r.project_id,r.id)=(c.project_id,c.run_id) JOIN lease l
                    ON (l.project_id,l.id)=(r.project_id,r.lease_id) ORDER BY c.cohort""").fetchall()
                assert rows == [
                    ("primary", 150, 4800, c.ref("program")),
                    ("replication", 150, 4950, c.ref("replicator")),
                ]
                assert db.execute("SELECT count(*) FROM research_append").fetchone() == (2,)
                assert db.execute("SELECT count(*) FROM evidence_judgment").fetchone() == (0,)
                assert db.execute(
                    "SELECT spent FROM budget_account WHERE id=%s", (c.ref("study/budget/action"),)
                ).fetchone() == (300,)
                db.execute(
                    "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s",
                    (c.ref("validator/grant"),),
                )
            with pytest.raises(Rejected):
                host.run()
            with psycopg.connect(dsn) as db:
                db.execute(
                    "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s",
                    (c.ref("wp03/results-reader"),),
                )
            with pytest.raises(Rejected):
                results()

        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            for role in (worker_role(name), scanner_role(name), "eureka_kernel_" + str(oid)):
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
