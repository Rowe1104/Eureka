"""Measure PostgreSQL lock settings and peak lock demand under concurrent migrations."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import URL

_CREATE_DATABASE_LOCK = 7_024_391_001


@dataclass(frozen=True)
class PostgresSettings:
    server_version: str
    max_locks_per_transaction: int
    max_connections: int
    max_prepared_transactions: int
    shared_buffers: str
    lock_table_capacity: int


@dataclass(frozen=True)
class LockPeakReport:
    settings: PostgresSettings
    workers: int
    iterations: int
    duration_s: float
    peak_total_locks: int
    peak_single_tx_locks: int
    peak_active_connections: int
    lock_utilization_pct: float
    real_error_preserved: bool
    leftover_databases: tuple[str, ...]
    passed: bool
    failure_reason: str | None = None


def read_postgres_settings(dsn: str) -> PostgresSettings:
    with psycopg.connect(dsn, autocommit=True) as conn:
        rows: dict[str, str] = {
            str(name): str(setting)
            for name, setting in conn.execute(
                """
                SELECT name, setting
                FROM pg_settings
                WHERE name IN (
                    'server_version',
                    'max_locks_per_transaction',
                    'max_connections',
                    'max_prepared_transactions',
                    'shared_buffers'
                )
                """
            ).fetchall()
        }
    max_locks = int(rows["max_locks_per_transaction"])
    max_conns = int(rows["max_connections"])
    max_prep = int(rows["max_prepared_transactions"])
    return PostgresSettings(
        server_version=rows["server_version"],
        max_locks_per_transaction=max_locks,
        max_connections=max_conns,
        max_prepared_transactions=max_prep,
        shared_buffers=rows["shared_buffers"],
        lock_table_capacity=max_locks * (max_conns + max_prep),
    )


def default_dsn_from_env() -> str:
    return make_conninfo(
        host=os.environ["POSTGRES_HOST"],
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    )


def _upgrade_one_ephemeral_db(admin_dsn: str, prefix: str) -> None:
    db_name = f"{prefix}{uuid4().hex}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(%s)", (_CREATE_DATABASE_LOCK,))
        try:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        finally:
            admin.execute("SELECT pg_advisory_unlock(%s)", (_CREATE_DATABASE_LOCK,))
        (role,) = admin.execute(
            "SELECT 'eureka_kernel_' || oid FROM pg_database WHERE datname=%s",
            (db_name,),
        ).fetchall()[0]
    try:
        cfg = Config("alembic.ini")
        cfg.attributes["recovery_url"] = URL.create(
            "postgresql+psycopg",
            username=os.environ["POSTGRES_USER"],
            password=os.environ["POSTGRES_PASSWORD"],
            host=os.environ["POSTGRES_HOST"],
            database=db_name,
        )
        command.upgrade(cfg, "head")
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def _verify_real_migration_error_is_not_swallowed(admin_dsn: str, prefix: str) -> bool:
    """Confirm invalid migration revision raises loudly instead of being swallowed."""
    db_name = f"{prefix}neg_{uuid4().hex}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(%s)", (_CREATE_DATABASE_LOCK,))
        try:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        finally:
            admin.execute("SELECT pg_advisory_unlock(%s)", (_CREATE_DATABASE_LOCK,))
    try:
        cfg = Config("alembic.ini")
        cfg.attributes["recovery_url"] = URL.create(
            "postgresql+psycopg",
            username=os.environ["POSTGRES_USER"],
            password=os.environ["POSTGRES_PASSWORD"],
            host=os.environ["POSTGRES_HOST"],
            database=db_name,
        )
        try:
            command.upgrade(cfg, "nonexistent_wp00_revision_sentinel")
        except Exception:
            return True
        return False
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def list_leftover_databases(admin_dsn: str, prefix: str) -> tuple[str, ...]:
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        rows = admin.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s ORDER BY datname",
            (prefix + "%",),
        ).fetchall()
    return tuple(row[0] for row in rows)


def run_lock_stress(
    admin_dsn: str,
    *,
    workers: int,
    iterations: int,
    sample_interval_s: float = 0.05,
) -> LockPeakReport:
    if workers < 1 or iterations < 1:
        raise ValueError("workers and iterations must be >= 1")
    settings = read_postgres_settings(admin_dsn)
    prefix = f"eureka_lockprobe_{uuid4().hex[:8]}_"
    stop = threading.Event()
    peaks = {"total_locks": 0, "single_tx_locks": 0, "active_connections": 0}

    def sampler() -> None:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            while not stop.is_set():
                total_locks = conn.execute("SELECT count(*) FROM pg_locks").fetchall()[0][0]
                single_tx = conn.execute(
                    """
                    SELECT coalesce(max(cnt), 0)
                    FROM (
                        SELECT pid, count(*) AS cnt
                        FROM pg_locks
                        GROUP BY pid
                    ) s
                    """
                ).fetchall()[0][0]
                active_conns = conn.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname IS NOT NULL"
                ).fetchall()[0][0]
                peaks["total_locks"] = max(peaks["total_locks"], int(total_locks))
                peaks["single_tx_locks"] = max(peaks["single_tx_locks"], int(single_tx))
                peaks["active_connections"] = max(peaks["active_connections"], int(active_conns))
                stop.wait(sample_interval_s)

    started = time.monotonic()
    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()
    failure_reason: str | None = None
    try:
        for _ in range(iterations):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(_upgrade_one_ephemeral_db, admin_dsn, prefix)
                    for _ in range(workers)
                ]
                for future in futures:
                    future.result()
    except Exception as exc:
        failure_reason = f"{type(exc).__name__}: {exc}"
    finally:
        stop.set()
        thread.join(timeout=5)

    duration_s = round(time.monotonic() - started, 3)
    real_error_preserved = _verify_real_migration_error_is_not_swallowed(admin_dsn, prefix)
    leftover = list_leftover_databases(admin_dsn, prefix)
    if not real_error_preserved and failure_reason is None:
        failure_reason = "Real migration error was swallowed"
    if leftover and failure_reason is None:
        failure_reason = f"Leftover probe databases: {', '.join(leftover)}"

    utilization = (
        round((peaks["total_locks"] / settings.lock_table_capacity) * 100.0, 2)
        if settings.lock_table_capacity > 0
        else 100.0
    )
    return LockPeakReport(
        settings=settings,
        workers=workers,
        iterations=iterations,
        duration_s=duration_s,
        peak_total_locks=peaks["total_locks"],
        peak_single_tx_locks=peaks["single_tx_locks"],
        peak_active_connections=peaks["active_connections"],
        lock_utilization_pct=utilization,
        real_error_preserved=real_error_preserved,
        leftover_databases=leftover,
        passed=failure_reason is None,
        failure_reason=failure_reason,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--iterations", type=int, default=2)
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--settings-only", action="store_true")
    args = parser.parse_args(argv)

    dsn = default_dsn_from_env()
    if args.settings_only:
        settings = read_postgres_settings(dsn)
        rendered = json.dumps(asdict(settings), indent=2, sort_keys=True)
        if args.output_json is not None:
            args.output_json.parent.mkdir(parents=True, exist_ok=True)
            args.output_json.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0

    report = run_lock_stress(dsn, workers=args.workers, iterations=args.iterations)
    rendered = json.dumps(asdict(report), indent=2, sort_keys=True)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    if not report.passed:
        print(f"PostgreSQL lock stress check FAILED: {report.failure_reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
