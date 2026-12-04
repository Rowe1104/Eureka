"""Helpers for private command tests in isolated databases."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

import psycopg
from psycopg import Connection

from eureka.dare.domain.authority import CommandContext, Consent, Manifest, Scope
from eureka.dare.postgres import PostgresAuthority


def manifest() -> Manifest:
    return Manifest("a" * 64, "b" * 64, uuid4())


def actor(database: str, *, governance: bool = False, ops: bool = False) -> UUID:
    identity = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            "INSERT INTO actor VALUES (%s,%s,%s,%s,%s)",
            (identity, uuid4(), "governance" if governance else "participant", governance, ops),
        )
    return identity


def new_context() -> CommandContext:
    # Base credentials for a new private project; replacements below remain explicitly typed.
    return CommandContext(uuid4(), uuid4(), uuid4(), 1, 0, 0, 0, uuid4(), uuid4())


def next_command(ctx: CommandContext, expected: int) -> CommandContext:
    return replace(ctx, command_id=uuid4(), correlation_id=uuid4(), expected_version=expected)


def consent(ctx: CommandContext) -> Consent:
    return Consent(
        ctx.grant,
        ctx.actor,
        ctx.consent_version,
        tuple(Scope),
        datetime.now(UTC) + timedelta(days=2),
    )


@dataclass
class Project:
    authority: PostgresAuthority
    ctx: CommandContext


def create(database: str, *, ops: bool = False) -> Project:
    ctx = replace(new_context(), actor=actor(database, governance=True, ops=ops))
    authority = PostgresAuthority(database)
    authority.create_project(ctx, manifest(), consent(ctx))
    return Project(authority, ctx)


@contextmanager
def inspect_as_kernel(database: str, project: UUID) -> Iterator[Connection]:
    """Exercise the storage role directly, independently of application checks."""
    with psycopg.connect(database) as db:
        db.execute("""SELECT set_config('role','eureka_kernel_' || oid,true)
                      FROM pg_database WHERE datname=current_database()""")
        db.execute("SELECT set_config('eureka.project_id',%s,true)", (str(project),))
        assert db.execute("""SELECT rolsuper,rolbypassrls,rolcanlogin FROM pg_roles
                             WHERE rolname=current_user""").fetchone() == (False, False, False)
        yield db


def wait_for_block(db: Connection, application: str, blocker: int) -> int:
    deadline = monotonic() + 4
    while monotonic() < deadline:
        row = db.execute(
            """SELECT pid FROM pg_stat_activity WHERE application_name=%s
                            AND %s=ANY(pg_blocking_pids(pid))""",
            (application, blocker),
        ).fetchone()
        if row:
            return int(row[0])
    raise AssertionError(f"No blocked transaction observed for {application}")
