"""Measure PostgreSQL lock settings and peak lock demand under concurrent migrations."""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

import psycopg
from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from sqlalchemy import URL

from eureka.dare.postgres_events import worker_role
from eureka.recovery import scanner_role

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
    samples: int
    duration_s: float
    peak_total_locks: int
    peak_single_tx_locks: int
    peak_active_connections: int
    lock_rows_pct_of_nominal_budget: float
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


@contextmanager
def _ephemeral_database(admin_dsn: str, prefix: str) -> Iterator[Config]:
    db_name = f"{prefix}{uuid4().hex}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(%s)", (_CREATE_DATABASE_LOCK,))
        try:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        finally:
            admin.execute("SELECT pg_advisory_unlock(%s)", (_CREATE_DATABASE_LOCK,))
        owned_roles: list[str] = []
        try:
            (oid,) = admin.execute(
                "SELECT oid FROM pg_database WHERE datname=%s", (db_name,)
            ).fetchone()
            roles = [f"eureka_kernel_{oid}", worker_role(db_name), scanner_role(db_name)]
            if admin.execute("SELECT FROM pg_roles WHERE rolname = ANY(%s)", (roles,)).fetchone():
                raise RuntimeError(f"Role already exists for probe database {db_name}")
            owned_roles = roles
            params = conninfo_to_dict(admin_dsn)
            cfg = Config("alembic.ini")
            cfg.attributes["recovery_url"] = URL.create(
                "postgresql+psycopg",
                username=params.get("user"),
                password=params.get("password"),
                host=params.get("host"),
                port=int(params.get("port", 5432)),
                database=db_name,
            )
            yield cfg
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db_name)))
            for role in owned_roles:
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def _upgrade_one_ephemeral_db(admin_dsn: str, prefix: str) -> None:
    with _ephemeral_database(admin_dsn, prefix) as cfg:
        command.upgrade(cfg, "head")


def _verify_real_migration_error_is_not_swallowed(admin_dsn: str, prefix: str) -> bool:
    revision = "nonexistent_wp00_revision_sentinel"
    with _ephemeral_database(admin_dsn, prefix) as cfg:
        try:
            command.upgrade(cfg, revision)
        except CommandError as exc:
            return revision in str(exc)
    return False


@dataclass
class LockSamples:
    samples: int = 0
    peak_total_locks: int = 0
    peak_single_tx_locks: int = 0
    peak_active_connections: int = 0


class LockSampler:
    def __init__(self, dsn: str, interval: float) -> None:
        self.dsn = dsn
        self.interval = interval
        self.samples = LockSamples()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._error: Exception | None = None

    def start(self) -> None:
        self._thread.start()

    def _sample(self) -> None:
        try:
            with psycopg.connect(
                self.dsn, autocommit=True, options="-c statement_timeout=5000"
            ) as conn:
                while True:
                    total, largest, active = conn.execute(
                        """
                        SELECT coalesce(sum(n), 0), coalesce(max(n), 0),
                               (SELECT count(*) FROM pg_stat_activity WHERE datname IS NOT NULL)
                        FROM (SELECT count(*) AS n FROM pg_locks GROUP BY pid) locks_per_backend
                        """
                    ).fetchone()
                    self.samples.peak_total_locks = max(self.samples.peak_total_locks, int(total))
                    self.samples.peak_single_tx_locks = max(
                        self.samples.peak_single_tx_locks, largest
                    )
                    self.samples.peak_active_connections = max(
                        self.samples.peak_active_connections, active
                    )
                    self.samples.samples += 1
                    if self._stop.wait(self.interval):
                        return
        except Exception as exc:
            self._error = exc

    def stop(self) -> LockSamples:
        self._stop.set()
        self._thread.join()
        if self._error is not None:
            raise RuntimeError(f"Lock sampling failed: {self._error}") from self._error
        if not self.samples.samples:
            raise RuntimeError("No lock samples collected")
        return self.samples


def list_leftover_databases(admin_dsn: str, prefix: str) -> tuple[str, ...]:
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        rows = admin.execute(
            "SELECT datname FROM pg_database WHERE starts_with(datname, %s) ORDER BY datname",
            (prefix,),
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
    sampler = LockSampler(admin_dsn, sample_interval_s)
    started = time.monotonic()
    sampler.start()
    failures: list[str] = []
    try:
        # Alembic's context proxy is process-global. Spawn a clean interpreter per lane.
        with ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            for _ in range(iterations):
                futures = [
                    pool.submit(_upgrade_one_ephemeral_db, admin_dsn, prefix)
                    for _ in range(workers)
                ]
                for future in futures:
                    future.result()
    except Exception as exc:
        failures.append(f"{type(exc).__name__}: {exc}")
    finally:
        try:
            sampler.stop()
        except RuntimeError as exc:
            failures.append(str(exc))

    duration_s = round(time.monotonic() - started, 3)
    real_error_preserved = False
    leftover: tuple[str, ...] = ()
    try:
        real_error_preserved = _verify_real_migration_error_is_not_swallowed(admin_dsn, prefix)
        if not real_error_preserved:
            failures.append("Expected invalid migration revision error was not observed")
    except Exception as exc:
        failures.append(f"Negative probe failed: {exc}")
    try:
        leftover = list_leftover_databases(admin_dsn, prefix)
        if leftover:
            failures.append(f"Leftover probe databases: {', '.join(leftover)}")
    except Exception as exc:
        failures.append(f"Probe cleanup check failed: {exc}")

    utilization = (
        round((sampler.samples.peak_total_locks / settings.lock_table_capacity) * 100.0, 2)
        if settings.lock_table_capacity > 0
        else 100.0
    )
    return LockPeakReport(
        settings=settings,
        workers=workers,
        iterations=iterations,
        samples=sampler.samples.samples,
        duration_s=duration_s,
        peak_total_locks=sampler.samples.peak_total_locks,
        peak_single_tx_locks=sampler.samples.peak_single_tx_locks,
        peak_active_connections=sampler.samples.peak_active_connections,
        lock_rows_pct_of_nominal_budget=utilization,
        real_error_preserved=real_error_preserved,
        leftover_databases=leftover,
        passed=not failures,
        failure_reason="; ".join(failures) or None,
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
        public_report = asdict(report)
        if report.failure_reason:
            public_report["failure_reason"] = "Probe failed; see the job log"
        args.output_json.write_text(json.dumps(public_report, indent=2) + "\n", encoding="utf-8")
    print(rendered)
    if not report.passed:
        print(f"PostgreSQL lock stress check FAILED: {report.failure_reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
