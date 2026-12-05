"""Upgrade the two deployed sibling revisions and a fresh database through the normal head."""

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import Connection, sql

from eureka.dare.postgres_research import PostgresResearch

from .authority_support import create, next_command
from .execution_support import profile
from .test_research import setup_case

MODEL = "m005_offline_model"
GOAL = "m006_goal_compilation"


def branch_schemas(db: Connection) -> tuple[bool, bool]:
    offline_model, goal = db.execute(
        """SELECT EXISTS(SELECT FROM pg_constraint
                         WHERE conrelid=to_regclass('executor_profile')
                           AND conname='executor_profile_kind_check'
                           AND pg_get_constraintdef(oid) LIKE '%''project_model_offline''%'),
                  to_regclass('research_goal') IS NOT NULL"""
    ).fetchall()[0]
    return offline_model, goal


def snapshot(db: Connection, tables: tuple[str, ...]) -> dict[str, list[tuple[object, ...]]]:
    return {
        table: db.execute(
            sql.SQL("SELECT t.* FROM {} AS t ORDER BY to_jsonb(t)").format(sql.Identifier(table))
        ).fetchall()
        for table in tables
    }


@pytest.mark.parametrize("start", [None, MODEL, GOAL], ids=["empty", MODEL, GOAL])
def test_upgrade_to_single_head(empty_database: str, start: str | None) -> None:
    config = Config("alembic.ini")
    if start is not None:
        command.upgrade(config, start)
    with psycopg.connect(empty_database) as db:
        if start is None:
            assert db.execute("SELECT to_regclass('alembic_version')").fetchone() == (None,)
        else:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(start,)]
        assert branch_schemas(db) == (start == MODEL, start == GOAL)

    tables: tuple[str, ...] = ()
    if start == MODEL:
        project = create(empty_database)
        with psycopg.connect(empty_database) as db:
            profile(db, project.ctx, "project_model_offline")
        tables = ("executor_profile", "domain_event")
    elif start == GOAL:
        case = setup_case(empty_database)
        PostgresResearch(empty_database).create_goal(next_command(case.ctx, 0), case.goal)
        tables = ("research_goal", "planned_window", "research_pack", "domain_event")
    with psycopg.connect(empty_database) as db:
        before = snapshot(db, tables)
        assert all(before.values())

    command.upgrade(config, "head")
    (head,) = ScriptDirectory.from_config(config).get_heads()
    with psycopg.connect(empty_database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)]
        assert branch_schemas(db) == (True, True)
        assert snapshot(db, tables) == before
