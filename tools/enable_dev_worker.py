"""Provision separate event and trusted DARE recovery logins in the disposable Compose stack."""

from os import environ

import psycopg
from psycopg import sql

from eureka.dare.postgres_events import worker_role
from eureka.recovery import scanner_role


def main() -> None:
    with psycopg.connect(
        host=environ["POSTGRES_HOST"],
        dbname=environ["POSTGRES_DB"],
        user=environ["POSTGRES_USER"],
        password=environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    ) as db:
        scanner = scanner_role(db.info.dbname)
        kernel = db.execute(
            "SELECT 'eureka_kernel_' || oid FROM pg_database WHERE datname=current_database()"
        ).fetchall()[0][0]
        if db.execute("SELECT FROM pg_roles WHERE rolname=%s", (scanner,)).fetchone() is None:
            db.execute(
                sql.SQL("CREATE ROLE {} NOINHERIT NOBYPASSRLS").format(sql.Identifier(scanner))
            )
        db.execute(
            sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(
                sql.Identifier(kernel), sql.Identifier(scanner)
            )
        )
        db.execute(
            sql.SQL("GRANT SELECT ON recovery_binding TO {}").format(sql.Identifier(scanner))
        )
        db.execute(
            sql.SQL("GRANT UPDATE(failures,last_error,retry_at) ON recovery_binding TO {}").format(
                sql.Identifier(scanner)
            )
        )
        db.execute(
            sql.SQL(
                "GRANT SELECT,UPDATE(failures,last_error,retry_at) ON decision_scan_progress TO {}"
            ).format(sql.Identifier(scanner))
        )
        for role, credential in (
            (worker_role(db.info.dbname), "EVENT_WORKER_PASSWORD"),
            (scanner, "RECOVERY_PASSWORD"),
        ):
            verifier = db.pgconn.encrypt_password(
                environ[credential].encode(), role.encode(), b"scram-sha-256"
            ).decode()
            db.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(verifier)
                )
            )


if __name__ == "__main__":
    main()
