"""Unit and negative-case tests for the parallel integration test runner."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO_ROOT / "tools" / "run_integration.py"


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("eureka_run_integration", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_synthetic_conftest(root: Path) -> None:
    (root / "conftest.py").write_text(
        """
import pytest


@pytest.fixture
def postgres() -> str:
    return "stack-postgres"


@pytest.fixture
def phase() -> str:
    return "empty"


@pytest.fixture
def connection(postgres: str) -> str:
    return postgres


@pytest.fixture
def s3() -> str:
    return "stack-s3"


@pytest.fixture
def empty_database(postgres: str) -> str:
    return f"isolated-from-{postgres}"


@pytest.fixture
def database(empty_database: str, request: pytest.FixtureRequest) -> str:
    return f"{empty_database}:{getattr(request, 'param', 'head')}"


@pytest.fixture
def helper_using_postgres(postgres: str) -> str:
    return f"shared-{postgres}"
""".lstrip(),
        encoding="utf-8",
    )


def _collect_partition_via_subprocess(target: Path) -> dict[str, list[str]]:
    code = (
        "import importlib.util, json, sys; "
        f"spec = importlib.util.spec_from_file_location('runner', {str(RUNNER_PATH)!r}); "
        "assert spec and spec.loader; "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules[spec.name] = mod; "
        "spec.loader.exec_module(mod); "
        "part = mod.collect_partition([sys.argv[1]]); "
        "print(json.dumps({'serial': list(part.serial), 'isolated': list(part.isolated)}))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code, str(target)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    data: dict[str, list[str]] = json.loads(lines[-1])
    return data


def test_build_shards_preserves_every_node_without_duplication() -> None:
    runner = _load_runner()
    nodes = [f"test_a.py::test_{index}" for index in range(13)]
    shards = runner.build_shards(nodes, 4)
    assert len(shards) == 4
    flattened = [node for shard in shards for node in shard]
    assert len(flattened) == len(nodes)
    assert set(flattened) == set(nodes)
    assert runner.build_shards(nodes[:2], 6) == [("test_a.py::test_0",), ("test_a.py::test_1",)]
    assert runner.build_shards([], 4) == []


def test_resolve_workers_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _load_runner()
    with pytest.raises(ValueError, match="workers must be >= 1"):
        runner.resolve_workers(0)
    with pytest.raises(ValueError, match="workers must be >= 1"):
        runner.resolve_workers(-2)

    monkeypatch.setenv("EUREKA_INTEGRATION_WORKERS", "not-a-number")
    with pytest.raises(ValueError, match="Invalid EUREKA_INTEGRATION_WORKERS"):
        runner.resolve_workers(None)

    monkeypatch.setenv("EUREKA_INTEGRATION_WORKERS", "0")
    with pytest.raises(ValueError, match="EUREKA_INTEGRATION_WORKERS must be >= 1"):
        runner.resolve_workers(None)

    monkeypatch.setenv("EUREKA_INTEGRATION_WORKERS", "3")
    assert runner.resolve_workers(None) == 3
    assert runner.resolve_workers(5) == 5


def test_resolve_phase_handles_valid_unset_and_invalid_values() -> None:
    runner = _load_runner()
    assert runner.resolve_phase(None) == ("unset", True)
    assert runner.resolve_phase("write") == ("write", True)
    assert runner.resolve_phase("empty") == ("empty", False)
    assert runner.resolve_phase("persisted") == ("persisted", False)
    with pytest.raises(ValueError, match="Unknown EUREKA_SMOKE_PHASE"):
        runner.resolve_phase("unknown")
    with pytest.raises(ValueError, match="Unknown EUREKA_SMOKE_PHASE"):
        runner.resolve_phase("")


def test_parse_junit_counts_handles_missing_corrupt_and_valid_reports(tmp_path: Path) -> None:
    runner = _load_runner()
    assert runner.parse_junit_counts(tmp_path / "missing.xml") is None

    corrupt = tmp_path / "corrupt.xml"
    corrupt.write_text("<testsuite", encoding="utf-8")
    assert runner.parse_junit_counts(corrupt) is None

    empty = tmp_path / "empty.xml"
    empty.write_text("<testsuites></testsuites>", encoding="utf-8")
    assert runner.parse_junit_counts(empty) is None

    valid = tmp_path / "valid.xml"
    valid.write_text(
        '<testsuites><testsuite tests="5" failures="1" errors="0" skipped="1"/></testsuites>',
        encoding="utf-8",
    )
    counts = runner.parse_junit_counts(valid)
    assert counts is not None
    assert (counts.tests, counts.failures, counts.errors, counts.skipped) == (5, 1, 0, 1)


def test_partition_is_fail_closed_for_stack_and_shared_fixtures(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    (tmp_path / "test_sample.py").write_text(
        """
import pytest


def test_iso_db(database: str) -> None:
    assert database.startswith("isolated-")


def test_iso_empty(empty_database: str) -> None:
    assert empty_database.startswith("isolated-")


@pytest.mark.parametrize("database", ["head"], indirect=True)
def test_iso_indirect(database: str) -> None:
    assert database.endswith(":head")


def test_stack_phase(postgres: str, phase: str) -> None:
    assert postgres and phase


def test_stack_postgres_only(postgres: str) -> None:
    assert postgres


def test_stack_connection(connection: str) -> None:
    assert connection


def test_stack_s3(s3: str) -> None:
    assert s3


def test_no_db() -> None:
    assert True


def test_mixed_db_and_postgres(database: str, postgres: str) -> None:
    assert database and postgres


def test_mixed_db_and_phase(database: str, phase: str) -> None:
    assert database and phase


def test_mixed_db_and_helper_pg(database: str, helper_using_postgres: str) -> None:
    assert database and helper_using_postgres
""".lstrip(),
        encoding="utf-8",
    )
    partition = _collect_partition_via_subprocess(tmp_path)
    isolated_names = {node.split("::")[-1] for node in partition["isolated"]}
    serial_names = {node.split("::")[-1] for node in partition["serial"]}

    assert isolated_names == {"test_iso_db", "test_iso_empty", "test_iso_indirect[head]"}
    assert serial_names == {
        "test_stack_phase",
        "test_stack_postgres_only",
        "test_stack_connection",
        "test_stack_s3",
        "test_no_db",
        "test_mixed_db_and_postgres",
        "test_mixed_db_and_phase",
        "test_mixed_db_and_helper_pg",
    }


def test_real_integration_partition_isolates_all_stack_and_phase_tests() -> None:
    partition = _collect_partition_via_subprocess(REPO_ROOT / "tests" / "integration")
    serial = set(partition["serial"])
    isolated = set(partition["isolated"])
    assert serial.isdisjoint(isolated)
    assert len(serial) + len(isolated) >= 191

    required_serial = {
        "tests/integration/test_authority.py::test_pending_survives_container_recreation",
        "tests/integration/test_budget.py::test_unknown_across_database_restart",
        "tests/integration/test_compose.py::test_postgres_persistence",
        "tests/integration/test_compose.py::test_postgres_rejects_wrong_password",
        "tests/integration/test_compose.py::test_object_persistence",
        "tests/integration/test_compose.py::test_s3_rejects_unsigned_bucket_listing",
        "tests/integration/test_compose.py::test_http_services_serve_existing_routes",
        "tests/integration/test_events.py::test_rebuild_survives_database_restart",
        "tests/integration/test_lease_recovery.py::test_recover_lease_after_database_restart",
    }
    assert required_serial.issubset(serial)


@pytest.mark.parametrize(
    ("phase_env", "expected_phase", "expect_isolated"),
    [
        (None, "unset", True),
        ("write", "write", True),
        ("empty", "empty", False),
        ("persisted", "persisted", False),
    ],
)
def test_phase_execution_policy_controls_isolated_tests(
    tmp_path: Path,
    phase_env: str | None,
    expected_phase: str,
    expect_isolated: bool,
) -> None:
    _write_synthetic_conftest(tmp_path)
    markers = tmp_path / "markers"
    markers.mkdir()
    (tmp_path / "test_phase_suite.py").write_text(
        f"""
from pathlib import Path

MARKERS = Path({str(markers)!r})


def test_serial_postgres(postgres: str) -> None:
    (MARKERS / "serial_postgres").write_text(postgres, encoding="utf-8")


def test_serial_phase(phase: str) -> None:
    (MARKERS / "serial_phase").write_text(phase, encoding="utf-8")


def test_serial_connection(connection: str) -> None:
    (MARKERS / "serial_connection").write_text(connection, encoding="utf-8")


def test_serial_s3(s3: str) -> None:
    (MARKERS / "serial_s3").write_text(s3, encoding="utf-8")


def test_serial_mixed_helper(database: str, helper_using_postgres: str) -> None:
    (MARKERS / "serial_mixed_helper").write_text(
        f"{{database}}|{{helper_using_postgres}}", encoding="utf-8"
    )


def test_iso_1(database: str) -> None:
    (MARKERS / "iso_1").write_text(database, encoding="utf-8")


def test_iso_2(empty_database: str) -> None:
    (MARKERS / "iso_2").write_text(empty_database, encoding="utf-8")


def test_iso_3(database: str) -> None:
    (MARKERS / "iso_3").write_text(database, encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "EUREKA_SMOKE_PHASE"}
    if phase_env is not None:
        env["EUREKA_SMOKE_PHASE"] = phase_env
    completed = subprocess.run(
        [sys.executable, str(RUNNER_PATH), "--workers", "2", str(tmp_path)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout
    executed = {path.name for path in markers.iterdir()}
    expected_serial = {
        "serial_postgres",
        "serial_phase",
        "serial_connection",
        "serial_s3",
        "serial_mixed_helper",
    }
    if expect_isolated:
        assert executed == expected_serial | {"iso_1", "iso_2", "iso_3"}
        assert (
            f"Integration plan (phase={expected_phase}): 8 collected "
            "(5 serial stack, 3 isolated across 2 worker(s))"
        ) in completed.stdout
        assert (
            f"Integration summary (phase={expected_phase}): 8/8 executed "
            "(5 serial, 3 isolated across 2 worker(s)), 8 passed"
        ) in completed.stdout
    else:
        assert executed == expected_serial
        assert (
            f"Integration plan (phase={expected_phase}): 8 collected "
            "(5 serial stack to execute, 3 isolated skipped as phase-invariant)"
        ) in completed.stdout
        assert (
            f"Integration summary (phase={expected_phase}): 5/8 executed "
            "(5 serial executed, 3 isolated skipped as phase-invariant), 5 passed"
        ) in completed.stdout


def test_parallel_run_executes_every_collected_node(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    markers = tmp_path / "markers"
    markers.mkdir()
    (tmp_path / "test_suite.py").write_text(
        f"""
from pathlib import Path

MARKERS = Path({str(markers)!r})


def test_serial_one(postgres: str) -> None:
    (MARKERS / "serial_one").write_text(postgres, encoding="utf-8")


def test_serial_two(phase: str) -> None:
    (MARKERS / "serial_two").write_text(phase, encoding="utf-8")


def test_iso_1(database: str) -> None:
    (MARKERS / "iso_1").write_text(database, encoding="utf-8")


def test_iso_2(database: str) -> None:
    (MARKERS / "iso_2").write_text(database, encoding="utf-8")


def test_iso_3(database: str) -> None:
    (MARKERS / "iso_3").write_text(database, encoding="utf-8")


def test_iso_4(database: str) -> None:
    (MARKERS / "iso_4").write_text(database, encoding="utf-8")


def test_iso_5(database: str) -> None:
    (MARKERS / "iso_5").write_text(database, encoding="utf-8")


def test_iso_6(database: str) -> None:
    (MARKERS / "iso_6").write_text(database, encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "EUREKA_SMOKE_PHASE"}
    completed = subprocess.run(
        [sys.executable, str(RUNNER_PATH), "--workers", "3", str(tmp_path)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout
    assert "8/8 executed (2 serial, 6 isolated across 3 worker(s)), 8 passed" in completed.stdout
    executed = {path.name for path in markers.iterdir()}
    assert executed == {
        "serial_one",
        "serial_two",
        "iso_1",
        "iso_2",
        "iso_3",
        "iso_4",
        "iso_5",
        "iso_6",
    }


def test_serial_failure_is_detected_and_aborts_shards(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    marker = tmp_path / "shard_ran"
    (tmp_path / "test_serial_fail.py").write_text(
        f"""
from pathlib import Path


def test_serial_boom(postgres: str) -> None:
    raise AssertionError("SENTINEL_SERIAL_FAILURE")


def test_isolated_never_runs(database: str) -> None:
    Path({str(marker)!r}).write_text(database, encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--workers",
            "2",
            "--diagnostics-dir",
            str(tmp_path / "diag"),
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert "SENTINEL_SERIAL_FAILURE" in completed.stdout
    summary = json.loads((tmp_path / "diag/summary.json").read_text())
    assert summary["executed"] == 1
    assert summary["failed"] == 1
    assert summary["integrity_errors"]
    assert (tmp_path / "diag/serial.xml").is_file()
    assert not marker.exists()


def test_parallel_shard_failure_is_detected(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    (tmp_path / "test_shard_fail.py").write_text(
        """
def test_serial_ok(postgres: str) -> None:
    assert postgres


def test_iso_ok_1(database: str) -> None:
    assert database


def test_iso_ok_2(database: str) -> None:
    assert database


def test_iso_ok_3(database: str) -> None:
    assert database


def test_iso_boom(database: str) -> None:
    raise AssertionError("SENTINEL_SHARD_FAILURE")


def test_iso_ok_4(database: str) -> None:
    assert database


def test_iso_ok_5(database: str) -> None:
    assert database
""".lstrip(),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(RUNNER_PATH), "--workers", "3", str(tmp_path)],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert "SENTINEL_SHARD_FAILURE" in completed.stdout
    assert "7/7 executed" in completed.stdout
    assert "1 failed" in completed.stdout


def test_collection_error_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "test_broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(RUNNER_PATH), "--workers", "2", str(tmp_path)],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert "pytest collection failed" in completed.stdout


def test_execution_count_mismatch_fails_closed(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    (tmp_path / "test_mismatch.py").write_text(
        """
def test_iso_one(database: str) -> None:
    assert database


def test_iso_two(database: str) -> None:
    assert database
""".lstrip(),
        encoding="utf-8",
    )
    code = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('runner', {str(RUNNER_PATH)!r}); "
        "assert spec and spec.loader; "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules[spec.name] = mod; "
        "spec.loader.exec_module(mod); "
        "raise SystemExit("
        "mod.run_suite([sys.argv[1]], workers=1, extra_args=['-k', 'test_iso_one']))"
    )
    env = {**os.environ, "EUREKA_SMOKE_PHASE": "write"}
    completed = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert "executed 1 != assigned 2" in completed.stdout


def test_empty_phase_serial_mismatch_fails_closed(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    (tmp_path / "test_serial_mismatch.py").write_text(
        """
def test_serial_one(postgres: str) -> None:
    assert postgres


def test_serial_two(phase: str) -> None:
    assert phase


def test_iso_skipped(database: str) -> None:
    assert database
""".lstrip(),
        encoding="utf-8",
    )
    code = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('runner', {str(RUNNER_PATH)!r}); "
        "assert spec and spec.loader; "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules[spec.name] = mod; "
        "spec.loader.exec_module(mod); "
        "raise SystemExit("
        "mod.run_suite([sys.argv[1]], workers=2, extra_args=['-k', 'test_serial_one']))"
    )
    env = {**os.environ, "EUREKA_SMOKE_PHASE": "empty"}
    completed = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert "executed 1 != assigned 2" in completed.stdout
    assert "1 isolated skipped as phase-invariant" in completed.stdout


def test_resource_aware_workers_bounds_by_cpu_memory_and_lock_budget() -> None:
    runner = _load_runner()
    assert runner.resource_aware_workers(16) == 4
    assert runner.resource_aware_workers(4, lock_table_capacity=6400, memory_mb=8192) == 2
    assert runner.resource_aware_workers(4, lock_table_capacity=12800, memory_mb=8192) == 4
    assert runner.resource_aware_workers(8, lock_table_capacity=12800, memory_mb=2048) == 1


def test_split_lock_heavy_isolated_separates_disaster_recovery() -> None:
    runner = _load_runner()
    parallel, lock_heavy = runner.split_lock_heavy_isolated(
        [
            "tests/integration/test_authority.py::test_a",
            "tests/integration/test_disaster_recovery.py::test_old_pair_keeps_denials[judged]",
            "tests/integration/test_events.py::test_b",
        ]
    )
    assert parallel == (
        "tests/integration/test_authority.py::test_a",
        "tests/integration/test_events.py::test_b",
    )
    assert lock_heavy == (
        "tests/integration/test_disaster_recovery.py::test_old_pair_keeps_denials[judged]",
    )


def test_diagnostics_dir_and_group_target_validation(tmp_path: Path) -> None:
    _write_synthetic_conftest(tmp_path)
    (tmp_path / "test_diag.py").write_text(
        "def test_iso(database: str) -> None:\n    assert database\n",
        encoding="utf-8",
    )
    diag = tmp_path / "diag"
    env = {k: v for k, v in os.environ.items() if k != "EUREKA_SMOKE_PHASE"}
    completed = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--workers",
            "2",
            "--diagnostics-dir",
            str(diag),
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout
    summary = json.loads((diag / "summary.json").read_text(encoding="utf-8"))
    assert summary["executed"] == 1
    assert summary["passed"] == 1
    assert (diag / "shard-1.xml").is_file()

    conflict = subprocess.run(
        [sys.executable, str(RUNNER_PATH), "--group", "web-workspace", str(tmp_path)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert conflict.returncode == 1
    assert "Specify either --group or explicit targets" in conflict.stdout


def test_memory_budget_uses_available_before_total(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 8192000 kB\nMemAvailable: 1024000 kB\n")
    runner = _load_runner()
    assert runner._available_memory_mb(meminfo) == 1000
    meminfo.write_text("MemTotal: 8192000 kB\n")
    assert runner._available_memory_mb(meminfo) == 8000


def test_sampler_failure_reaches_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_runner()
    import psycopg

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("sample failure sentinel")

    monkeypatch.setattr(psycopg, "connect", fail)
    sampler = module.LockSampler("unused", interval=0.01)
    sampler.start()
    with pytest.raises(RuntimeError, match="sample failure sentinel"):
        sampler.stop()
    assert sampler.samples.samples == 0
