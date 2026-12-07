"""Run with pytest and the repository's isolated integration fixtures in the verify image."""

from uuid import UUID, uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client
from psycopg import sql

from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import Link, Program, ResearchDraft, ResearchUnit
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.research_reads import ResearchReads
from tests.integration.authority_support import next_command
from tests.integration.test_research import setup_case
from tests.integration.test_research_reads import credential


def test_two_project_research_versions(database: str, objects: tuple[S3Client, S3Client]) -> None:
    first, second = setup_case(database), setup_case(database)
    foundation = PostgresResearchFoundation(
        database, MaterialStore(objects[1], QUARANTINE, MATERIALS)
    )
    roots: dict[UUID, UUID] = {}
    for case in (first, second):
        PostgresResearch(database).create_goal(next_command(case.ctx, 0), case.goal)
        roots[case.goal.id] = foundation.record_research_version(
            next_command(case.ctx, 0),
            ResearchDraft(
                goal_ref=case.goal.id,
                record_id=case.goal.id,
                source_refs=(case.source,),
                payload=Program(scope="synthetic", category="primary", account_refs=()),
            ),
        )
    for own, foreign in ((first, second), (second, first)):
        token = uuid4().hex
        reads = ResearchReads(
            database,
            own.ctx.project,
            uuid4().hex,
            (credential(own.ctx, token, (Scope.RESEARCH_READ,)),),
        )
        assert [r["goal_ref"] for r in reads.research_foundation(token, "", None)["items"]] == [
            str(own.goal.id)
        ]
        assert [
            r["version_ref"] for r in reads.research_foundation(token, "", own.goal.id)["records"]
        ] == [str(roots[own.goal.id])]
        with pytest.raises(Rejected, match="^not_found$"):
            reads.research_foundation(token, "", foreign.goal.id)
        base = ResearchDraft(
            goal_ref=own.goal.id,
            record_id=uuid4(),
            source_refs=(own.source,),
            links=(Link(role="program", version_ref=roots[own.goal.id]),),
            payload=ResearchUnit(question="Synthetic question", phenomenon="Synthetic count"),
        )
        for changed, reason in (
            ({"source_refs": (foreign.source,)}, "material_scope"),
            ({"links": (Link(role="program", version_ref=roots[foreign.goal.id]),)}, "forbidden"),
        ):
            with pytest.raises(Rejected, match=f"^{reason}$"):
                foundation.record_research_version(
                    next_command(own.ctx, 0), base.model_copy(update=changed)
                )
    with psycopg.connect(database) as db:
        for table in ("research_version", "research_command"):
            assert db.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone() == (2,)
