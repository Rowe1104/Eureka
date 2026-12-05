"""Alembic entry point for a dedicated PostgreSQL migration connection."""

import logging
from os import environ

from alembic import context
from sqlalchemy import URL, create_engine
from sqlalchemy.pool import NullPool

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

url = context.config.attributes.get("recovery_url") or URL.create(
    "postgresql+psycopg",
    username=environ["POSTGRES_USER"],
    password=environ["POSTGRES_PASSWORD"],
    host=environ["POSTGRES_HOST"],
    database=environ["POSTGRES_DB"],
)

if context.is_offline_mode():
    context.configure(url=url, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            context.configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
