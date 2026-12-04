"""Enable the database-specific worker login in the disposable Compose stack."""

from os import environ

import psycopg
from psycopg import sql

from eureka.dare.postgres_events import worker_role


def main() -> None:
    with psycopg.connect(
        host=environ["POSTGRES_HOST"],
        dbname=environ["POSTGRES_DB"],
        user=environ["POSTGRES_USER"],
        password=environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    ) as db:
        role = worker_role(db.info.dbname)
        verifier = db.pgconn.encrypt_password(
            environ["EVENT_WORKER_PASSWORD"].encode(), role.encode(), b"scram-sha-256"
        ).decode()
        db.execute(
            sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(verifier)
            )
        )


if __name__ == "__main__":
    main()
