"""Pytest plugin that observes the committed state at the real counter dispatch boundary."""

import json
from collections.abc import Iterator
from os import environ
from subprocess import CompletedProcess
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from eureka import counter_experiment, private_mechanism


@pytest.fixture(autouse=True)
def check_committed_dispatch(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    cases = {
        "test_counter_intervention[complete]": (["primary", "replication"], 2),
        "test_counter_intervention[lost_delivery]": (["primary", "replication"], 2),
        "test_counter_intervention[executor_failure]": (["primary"], 0),
        "test_counter_intervention[short_budget]": ([], 0),
    }
    if request.node.name not in cases:
        yield
        return

    postgres = request.getfixturevalue("postgres")
    original_init = counter_experiment.CounterProgram.__init__
    subprocess = counter_experiment.subprocess
    constructed: list[str] = []
    started: list[int] = []

    def observe(
        program: counter_experiment.CounterProgram,
        allocation: list[tuple[str, int, tuple[str, ...]]],
    ) -> None:
        primary = allocation[0][1] % 2 == 1
        cohort = "primary" if primary else "replication"
        expected = {"action": 150, "world_tick": 4800 if primary else 4950}
        dsn = make_conninfo(postgres, dbname=environ["POSTGRES_DB"])
        # A fresh connection observes committed rows only, while no program can have run yet.
        with psycopg.connect(dsn) as db:
            ((project, run),) = db.execute(
                "SELECT project_id,run_id FROM counter_invocation WHERE cohort=%s", (cohort,)
            ).fetchall()
            assert db.execute(
                "SELECT count(*) FROM counter_measurement WHERE (project_id,run_id)=(%s,%s)",
                (project, run),
            ).fetchone() == (0,)
            meter = db.execute(
                """SELECT a.unit_ref,r.cap,r.remaining,r.unknown_held,l.amount,l.spent_delta
                FROM reservation r JOIN budget_account a
                    ON (a.project_id,a.id)=(r.project_id,r.account_id)
                JOIN budget_ledger l ON (l.project_id,l.run_id,l.account_id)=
                    (r.project_id,r.run_id,r.account_id)
                WHERE (r.project_id,r.run_id)=(%s,%s) AND a.kind='resource' AND l.kind='unknown'""",
                (project, run),
            ).fetchall()
            assert sorted(meter) == sorted(
                (unit, amount, amount, amount, amount, 0) for unit, amount in expected.items()
            )
            assert db.execute(
                """SELECT a.visibility FROM context_item c JOIN artifact_version a
                    ON (a.project_id,a.id)=(c.project_id,c.artifact_id)
                WHERE (c.project_id,c.run_id)=(%s,%s)""",
                (project, run),
            ).fetchall() == [("public",)]
        constructed.append(cohort)
        original_init(program, allocation)

    def observe_child(command: list[str], **options: Any) -> CompletedProcess[bytes]:
        allocation = json.loads(options["input"])
        assert len(allocation) == 30 and all(len(row) == 3 for row in allocation)
        assert all(unit == f"n{length}" and len(arms) == 5 for unit, length, arms in allocation)
        assert options["env"] == {} and options["timeout"] == 3
        assert command[1:4] == ["-I", "-S", "-B"]
        started.append(len(allocation))
        return subprocess.run(command, **options)

    monkeypatch.setattr(counter_experiment.CounterProgram, "__init__", observe)
    monkeypatch.setattr(
        counter_experiment,
        "subprocess",
        SimpleNamespace(run=observe_child, SubprocessError=subprocess.SubprocessError),
    )
    if request.node.name == "test_counter_intervention[executor_failure]":
        original_run = private_mechanism.CounterStudy.run

        def check_failure(
            study: private_mechanism.CounterStudy, context: UUID | None = None
        ) -> dict[str, object]:
            result = original_run(study, context)
            cohorts = result["cohorts"]
            assert isinstance(cohorts, dict) and set(cohorts) == {"primary", "replication"}
            for row in cohorts.values():
                assert row["verdict"] == "inconclusive"
                assert (row["planned_slots"], row["received_slots"], row["effective_units"]) == (
                    150,
                    0,
                    0,
                )
                assert len(row["missing"]) == 150 and row["interval"] is None
            dsn = make_conninfo(postgres, dbname=environ["POSTGRES_DB"])
            with psycopg.connect(dsn) as db:
                assert db.execute(
                    """SELECT a.unit_ref,r.unknown_held FROM reservation r JOIN budget_account a
                        ON (a.project_id,a.id)=(r.project_id,r.account_id)
                    WHERE r.closed AND r.unknown_held>0 ORDER BY a.unit_ref"""
                ).fetchall() == [("action", 150), ("world_tick", 4800)]
                assert db.execute("SELECT count(*) FROM meter_evidence").fetchone() == (0,)
            return result

        monkeypatch.setattr(private_mechanism.CounterStudy, "run", check_failure)
    yield
    cohorts, count = cases[request.node.name]
    assert constructed == cohorts
    assert len(started) == count
