"""Run integration tests with fail-closed serial stack isolation and parallel DB shards."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from _pytest.junitxml import mangle_test_address

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ci_groups import (  # noqa: E402
    ALL_GROUP_NAMES,
    LOCK_HEAVY_TEST_FILES,
    resolve_group_targets,
)
from compose_lanes import WRITE_LANES, assigned_isolated, collection_digest  # noqa: E402
from measure_pg_locks import LockSampler, read_postgres_settings  # noqa: E402

STACK_FIXTURES = frozenset({"phase", "connection", "s3"})
MAX_DEFAULT_WORKERS = 4
# Four concurrent full upgrades reached 1,897 lock rows for one backend on PG 16.16.
ESTIMATED_LOCKS_PER_WORKER = 2000
TARGET_LOCK_UTILIZATION = 0.65
MEMORY_MB_PER_WORKER = 1536
VALID_PHASES = frozenset({"empty", "write", "persisted"})
PHASE_SKIP_ISOLATED = frozenset({"empty", "persisted"})
TEST_TIMINGS = frozenset(
    {"create_db_lock_s", "create_db_s", "upgrade_fixture_s", "test_call_s", "drop_db_roles_s"}
)


@dataclass(frozen=True)
class Partition:
    rootdir: Path
    serial: tuple[str, ...]
    isolated: tuple[str, ...]

    @property
    def total(self) -> int:
        return len(self.serial) + len(self.isolated)


@dataclass(frozen=True)
class JUnitCounts:
    tests: int
    failures: int
    errors: int
    skipped: int


@dataclass(frozen=True)
class GroupResult:
    label: str
    node_ids: tuple[str, ...]
    returncode: int
    duration_s: float
    output: str
    counts: JUnitCounts | None
    junit_path: Path | None = None


def _available_memory_mb(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    if not meminfo.is_file():
        return None
    try:
        fields = dict(
            line.split(":", 1) for line in meminfo.read_text().splitlines() if ":" in line
        )
        value = fields.get("MemAvailable", fields.get("MemTotal"))
        return int(value.split()[0]) // 1024 if value else None
    except (OSError, ValueError, IndexError):
        return None


def _postgres_dsn_from_env() -> str | None:
    required = ("POSTGRES_HOST", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD")
    if not all(os.environ.get(key) for key in required):
        return None
    import psycopg.conninfo

    return psycopg.conninfo.make_conninfo(
        host=os.environ["POSTGRES_HOST"],
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    )


def resource_aware_workers(
    cpus: int,
    *,
    lock_table_capacity: int | None = None,
    memory_mb: int | None = None,
) -> int:
    """Compute a bounded worker count from CPU, memory, and PostgreSQL lock budget."""
    cap = max(1, min(MAX_DEFAULT_WORKERS, max(1, cpus)))
    if memory_mb is not None:
        memory_cap = max(1, memory_mb // MEMORY_MB_PER_WORKER)
        cap = min(cap, memory_cap)
    if lock_table_capacity is not None and lock_table_capacity > 0:
        lock_cap = max(
            1,
            int((lock_table_capacity * TARGET_LOCK_UTILIZATION) // ESTIMATED_LOCKS_PER_WORKER),
        )
        cap = min(cap, lock_cap)
    return max(1, cap)


def default_workers() -> int:
    cpus = os.cpu_count() or 1
    memory_mb = _available_memory_mb()
    lock_capacity: int | None = None
    dsn = _postgres_dsn_from_env()
    if dsn is not None:
        lock_capacity = read_postgres_settings(dsn).lock_table_capacity
    return resource_aware_workers(cpus, lock_table_capacity=lock_capacity, memory_mb=memory_mb)


def resolve_workers(cli_workers: int | None) -> int:
    if cli_workers is not None:
        if cli_workers < 1:
            raise ValueError("workers must be >= 1")
        return cli_workers
    raw = os.environ.get("EUREKA_INTEGRATION_WORKERS")
    if raw is None or not raw.strip():
        return default_workers()
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid EUREKA_INTEGRATION_WORKERS: {raw!r}") from exc
    if value < 1:
        raise ValueError("EUREKA_INTEGRATION_WORKERS must be >= 1")
    return value


def is_isolated_item(item: pytest.Item) -> bool:
    """Return True only when an item is proven to use an isolated per-test database."""
    if not isinstance(item, pytest.Function):
        return False
    fixturenames = set(item.fixturenames)
    if "empty_database" not in fixturenames:
        return False
    if fixturenames & STACK_FIXTURES:
        return False
    try:
        direct_params = set(inspect.signature(item.obj).parameters)
    except (TypeError, ValueError):
        return False
    if "postgres" in direct_params:
        return False
    fixtureinfo = getattr(item, "_fixtureinfo", None)
    name2fixturedefs = getattr(fixtureinfo, "name2fixturedefs", None)
    if not isinstance(name2fixturedefs, dict):
        return False
    for name in fixturenames:
        if name == "empty_database":
            continue
        for fixturedef in name2fixturedefs.get(name, ()):
            argnames = getattr(fixturedef, "argnames", ())
            if "postgres" in argnames:
                return False
    return True


def split_lock_heavy_isolated(
    isolated_node_ids: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Separate lock-heavy multi-DB tests from parallel Alembic shard tests."""
    parallel: list[str] = []
    lock_heavy: list[str] = []
    for node_id in isolated_node_ids:
        file_part = node_id.split("::", 1)[0].replace("\\", "/").lstrip("./")
        if file_part in LOCK_HEAVY_TEST_FILES:
            lock_heavy.append(node_id)
        else:
            parallel.append(node_id)
    return tuple(parallel), tuple(lock_heavy)


class _PartitionCollector:
    def __init__(self) -> None:
        self.rootdir: Path | None = None
        self.serial: list[str] = []
        self.isolated: list[str] = []

    def pytest_collection_modifyitems(
        self,
        config: pytest.Config,
        items: list[pytest.Item],
    ) -> None:
        self.rootdir = Path(config.rootpath)
        for item in items:
            if is_isolated_item(item):
                self.isolated.append(item.nodeid)
            else:
                self.serial.append(item.nodeid)


def collect_partition(targets: Sequence[str]) -> Partition:
    collector = _PartitionCollector()
    exit_code = pytest.main(
        ["--collect-only", "-qq", "-p", "no:cacheprovider", *targets],
        plugins=[collector],
    )
    if exit_code != 0:
        raise RuntimeError(f"pytest collection failed with exit code {exit_code}")
    partition = Partition(
        rootdir=collector.rootdir or Path.cwd(),
        serial=tuple(collector.serial),
        isolated=tuple(collector.isolated),
    )
    if partition.total == 0:
        raise RuntimeError("No integration tests collected")
    unique = set(partition.serial) | set(partition.isolated)
    if len(unique) != partition.total:
        raise RuntimeError("Duplicate node IDs detected during partition")
    return partition


def build_shards(node_ids: Sequence[str], workers: int) -> list[tuple[str, ...]]:
    if workers < 1:
        raise ValueError("workers must be >= 1")
    if not node_ids:
        return []
    shard_count = min(workers, len(node_ids))
    return [tuple(node_ids[index::shard_count]) for index in range(shard_count)]


def parse_junit_counts(path: Path) -> JUnitCounts | None:
    if not path.is_file():
        return None
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return None
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        return None
    return JUnitCounts(
        tests=sum(int(suite.attrib.get("tests", "0")) for suite in suites),
        failures=sum(int(suite.attrib.get("failures", "0")) for suite in suites),
        errors=sum(int(suite.attrib.get("errors", "0")) for suite in suites),
        skipped=sum(int(suite.attrib.get("skipped", "0")) for suite in suites),
    )


def run_pytest_group(
    label: str,
    node_ids: Sequence[str],
    junit_path: Path,
    cwd: Path,
    extra_args: Sequence[str] = (),
    env_overrides: dict[str, str] | None = None,
) -> GroupResult:
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-v",
        "--durations=5",
        f"--junitxml={junit_path}",
        *extra_args,
        "--",
        *node_ids,
    ]
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
        # Match the run-wide DB audit prefix while keeping the lane identifiable in pg_database.
        lane = junit_path.stem
        env["EUREKA_TEST_LANE"] = (
            lane.split("-")[-1]
            if lane.startswith("shard-")
            else ("h" if lane == "isolated-serial" else "s")
        )
    started = monotonic()
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    duration = monotonic() - started
    return GroupResult(
        label=label,
        node_ids=tuple(node_ids),
        returncode=completed.returncode,
        duration_s=duration,
        output=completed.stdout,
        counts=parse_junit_counts(junit_path),
        junit_path=junit_path,
    )


def _print_result(result: GroupResult) -> None:
    print(
        f"=== [{result.label}] {len(result.node_ids)} tests "
        f"(rc={result.returncode}, {result.duration_s:.2f}s) ===",
        flush=True,
    )
    if result.output:
        print(result.output, end="" if result.output.endswith("\n") else "\n", flush=True)


def resolve_phase(raw_phase: str | None) -> tuple[str, bool]:
    """Return (phase_label, run_isolated) for EUREKA_SMOKE_PHASE.

    When EUREKA_SMOKE_PHASE is 'empty' or 'persisted', phase-invariant
    isolated-database tests are skipped and only serial stack tests execute.
    When 'write' or unset, both serial and isolated tests execute.
    """
    if raw_phase is None:
        return "unset", True
    if raw_phase not in VALID_PHASES:
        raise ValueError(f"Unknown EUREKA_SMOKE_PHASE: {raw_phase!r}")
    return raw_phase, raw_phase not in PHASE_SKIP_ISOLATED


def export_junit(source: Path, target: Path) -> None:
    """Export test identity, timing and verdict without tracebacks, SQL or captured data."""
    root = ET.parse(source).getroot()
    timings = {
        case: [
            {"name": name, "value": value}
            for prop in case.findall("properties/property")
            if (name := prop.get("name", "")) in TEST_TIMINGS
            and re.fullmatch(r"[0-9]{1,8}\.[0-9]{6}", value := prop.get("value", ""))
        ]
        for case in root.iter("testcase")
    }
    for node in root.iter():
        node.text = None
        node.tail = None
        allowed = {
            "name",
            "classname",
            "time",
            "tests",
            "errors",
            "failures",
            "skipped",
            "timestamp",
        }
        node.attrib = {key: value for key, value in node.attrib.items() if key in allowed}
        for child in list(node):
            if child.tag not in {"testsuite", "testcase", "error", "failure", "skipped"}:
                node.remove(child)
    for case, measurements in timings.items():
        if measurements:
            props = ET.Element("properties")
            for measurement in measurements:
                ET.SubElement(props, "property", measurement)
            case.insert(0, props)
    ET.ElementTree(root).write(target, encoding="utf-8", xml_declaration=True)


def _find_leftover_databases(dsn: str, run_id: str) -> tuple[str, ...]:
    prefix = f"eureka_test_{run_id}_"
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE starts_with(datname, %s) ORDER BY datname",
            (prefix,),
        ).fetchall()
    return tuple(row[0] for row in rows)


def run_suite(
    targets: Sequence[str],
    workers: int,
    extra_args: Sequence[str] = (),
    *,
    groups: Sequence[str] = (),
    diagnostics_dir: Path | None = None,
    write_coverage: Path | None = None,
    write_lane: str | None = None,
) -> int:
    started = monotonic()
    started_at = datetime.now(UTC).isoformat()
    phase, run_isolated = resolve_phase(os.environ.get("EUREKA_SMOKE_PHASE"))
    run_id = uuid4().hex[:8]
    partition = collect_partition(targets)
    collection_hash = collection_digest((*partition.serial, *partition.isolated))
    if write_lane is not None:
        if (
            phase != "write"
            or write_lane not in WRITE_LANES
            or diagnostics_dir is None
            or write_coverage is None
        ):
            raise ValueError("Distributed write requires a verified write plan and diagnostics")
        manifest = json.loads(write_coverage.read_text())
        if not manifest["full_reason"] or manifest["covered"]:
            raise ValueError("Distributed write requires full execution without component credit")
        partition = Partition(
            partition.rootdir,
            partition.serial if write_lane == "stack" else (),
            assigned_isolated(*split_lock_heavy_isolated(partition.isolated), write_lane),
        )
    planned_isolated = partition.isolated if run_isolated else ()
    credited: dict[str, str] = {}
    if write_coverage is not None:
        if phase != "write" or groups:
            raise ValueError("Component coverage is only valid for the L2 write phase")
        manifest = json.loads(write_coverage.read_text())
        if manifest["passed"] is not True:
            raise ValueError("Unverified L2 coverage manifest")
        coverage = manifest["covered"]
        credited = {node: coverage[node] for node in planned_isolated if node in coverage}
        planned_isolated = tuple(node for node in planned_isolated if node not in credited)
        print(
            f"L2 write coverage: {len(credited)} exact isolated node IDs passed in L1; {partition.total - len(credited)} remain",
            flush=True,
        )
    skipped_isolated = 0 if run_isolated else len(partition.isolated)
    parallel_isolated, lock_heavy_isolated = split_lock_heavy_isolated(planned_isolated)
    shards = build_shards(parallel_isolated, workers)
    expected_tests = len(partition.serial) + len(planned_isolated)

    if run_isolated:
        heavy_note = (
            f", {len(lock_heavy_isolated)} lock-heavy isolated serial"
            if lock_heavy_isolated
            else ""
        )
        print(
            f"Integration plan (phase={phase}): {partition.total} collected "
            f"({len(partition.serial)} serial stack, "
            f"{len(parallel_isolated)} isolated across {len(shards)} worker(s){heavy_note})",
            flush=True,
        )
    else:
        print(
            f"Integration plan (phase={phase}): {partition.total} collected "
            f"({len(partition.serial)} serial stack to execute, "
            f"{skipped_isolated} isolated skipped as phase-invariant)",
            flush=True,
        )

    dsn = _postgres_dsn_from_env()
    sampler = LockSampler(dsn, interval=0.2) if (dsn is not None and run_isolated) else None
    if sampler is not None:
        sampler.start()

    results: list[GroupResult] = []
    observed_nodes: dict[str, str] = {}
    env_overrides = {"EUREKA_TEST_RUN_ID": run_id}
    integrity_errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="eureka-integration-") as tmpdir:
        tmp = Path(tmpdir)
        try:
            if partition.serial:
                serial_result = run_pytest_group(
                    "serial",
                    partition.serial,
                    tmp / "serial.xml",
                    cwd=partition.rootdir,
                    extra_args=extra_args,
                    env_overrides=env_overrides,
                )
                _print_result(serial_result)
                results.append(serial_result)
                if (shards or lock_heavy_isolated) and (
                    serial_result.returncode != 0
                    or serial_result.counts is None
                    or serial_result.counts.tests != len(partition.serial)
                    or serial_result.counts.failures != 0
                    or serial_result.counts.errors != 0
                ):
                    print("Serial stack lane failed; aborting before parallel shards.", flush=True)
                    shards = []
                    lock_heavy_isolated = ()

            if len(shards) == 1:
                shard_result = run_pytest_group(
                    "shard 1/1",
                    shards[0],
                    tmp / "shard-1.xml",
                    cwd=partition.rootdir,
                    extra_args=extra_args,
                    env_overrides=env_overrides,
                )
                _print_result(shard_result)
                results.append(shard_result)
            elif len(shards) > 1:
                with ThreadPoolExecutor(max_workers=len(shards)) as pool:
                    futures = [
                        pool.submit(
                            run_pytest_group,
                            f"shard {index}/{len(shards)}",
                            shard,
                            tmp / f"shard-{index}.xml",
                            partition.rootdir,
                            extra_args,
                            env_overrides,
                        )
                        for index, shard in enumerate(shards, start=1)
                    ]
                    for future in as_completed(futures):
                        shard_result = future.result()
                        _print_result(shard_result)
                        results.append(shard_result)

            if lock_heavy_isolated:
                heavy_result = run_pytest_group(
                    "isolated-serial",
                    lock_heavy_isolated,
                    tmp / "isolated-serial.xml",
                    cwd=partition.rootdir,
                    extra_args=extra_args,
                    env_overrides=env_overrides,
                )
                _print_result(heavy_result)
                results.append(heavy_result)
        except Exception as exc:
            integrity_errors.append(f"Test execution failed: {type(exc).__name__}: {exc}")
        finally:
            if diagnostics_dir is not None:
                diagnostics_dir.mkdir(parents=True, exist_ok=True)
                collected = {}
                for node in (*partition.serial, *partition.isolated):
                    address = mangle_test_address(node)
                    collected[(".".join(address[:-1]), address[-1])] = node
                for xml_file in tmp.glob("*.xml"):
                    try:
                        for case in ET.parse(xml_file).iter("testcase"):
                            node = collected.get((case.get("classname"), case.get("name")))
                            if node is None or node in observed_nodes:
                                integrity_errors.append("Unexpected or duplicated JUnit node")
                                continue
                            outcome = next(
                                (
                                    tag
                                    for tag in ("failure", "error", "skipped")
                                    if case.find(tag) is not None
                                ),
                                "passed",
                            )
                            observed_nodes[node] = outcome
                        export_junit(xml_file, diagnostics_dir / xml_file.name)
                    except (ET.ParseError, OSError) as exc:
                        integrity_errors.append(f"JUnit export failed: {exc}")

    telemetry = None
    if sampler is not None:
        try:
            telemetry = sampler.stop()
        except Exception as exc:
            integrity_errors.append(f"Lock telemetry failed: {exc}")
    leftover_dbs: tuple[str, ...] = ()
    if dsn is not None:
        try:
            leftover_dbs = _find_leftover_databases(dsn, run_id)
        except Exception as exc:
            integrity_errors.append(f"Database cleanup check failed: {exc}")

    elapsed = monotonic() - started
    total_tests = 0
    total_failures = 0
    total_errors = 0
    total_skipped = 0

    for result in results:
        if result.returncode != 0:
            integrity_errors.append(f"{result.label}: pytest exited with code {result.returncode}")
        if result.counts is None:
            integrity_errors.append(f"{result.label}: missing or unreadable JUnit report")
            continue
        if result.counts.tests != len(result.node_ids):
            integrity_errors.append(
                f"{result.label}: executed {result.counts.tests} != assigned {len(result.node_ids)}"
            )
        total_tests += result.counts.tests
        total_failures += result.counts.failures
        total_errors += result.counts.errors
        total_skipped += result.counts.skipped

    if total_tests != expected_tests:
        integrity_errors.append(f"total executed {total_tests} != expected {expected_tests}")

    if leftover_dbs:
        integrity_errors.append(
            f"leftover test databases for run {run_id}: {', '.join(leftover_dbs)}"
        )
    if write_coverage is not None and (
        set(observed_nodes) & credited.keys()
        or set(observed_nodes) | credited.keys() != set(partition.serial + partition.isolated)
    ):
        integrity_errors.append(
            "L2 write observations and credited nodes do not partition the collection"
        )

    total_passed = total_tests - total_failures - total_errors - total_skipped
    if run_isolated:
        heavy_summary = (
            f", {len(lock_heavy_isolated)} lock-heavy serial" if lock_heavy_isolated else ""
        )
        print(
            f"Integration summary (phase={phase}): {total_tests}/{partition.total} executed "
            f"({len(partition.serial)} serial, {len(parallel_isolated)} isolated across "
            f"{len(shards)} worker(s){heavy_summary}), {total_passed} passed, {total_skipped} skipped, "
            f"{total_failures} failed, {total_errors} errors in {elapsed:.2f}s",
            flush=True,
        )
    else:
        print(
            f"Integration summary (phase={phase}): {total_tests}/{partition.total} executed "
            f"({len(partition.serial)} serial executed, {skipped_isolated} isolated skipped as "
            f"phase-invariant), {total_passed} passed, {total_skipped} skipped, "
            f"{total_failures} failed, {total_errors} errors in {elapsed:.2f}s",
            flush=True,
        )

    settings = None
    if telemetry is not None and dsn is not None:
        try:
            settings = read_postgres_settings(dsn)
        except Exception as exc:
            integrity_errors.append(f"Lock settings unavailable: {exc}")
    if settings is not None and telemetry is not None:
        util = (
            round((telemetry.peak_total_locks / settings.lock_table_capacity) * 100.0, 2)
            if settings.lock_table_capacity > 0
            else 0.0
        )
        print(
            f"PostgreSQL lock telemetry (PG {settings.server_version}): "
            f"max_locks_per_transaction={settings.max_locks_per_transaction}, "
            f"max_connections={settings.max_connections}, "
            f"capacity={settings.lock_table_capacity}, "
            f"peak_total_locks={telemetry.peak_total_locks} ({util}% of nominal lock budget), "
            f"peak_single_tx_locks={telemetry.peak_single_tx_locks}, "
            f"peak_active_connections={telemetry.peak_active_connections}",
            flush=True,
        )

    if diagnostics_dir is not None:
        summary_payload = {
            "run_id": run_id,
            "started_at": started_at,
            "ended_at": datetime.now(UTC).isoformat(),
            "phase": phase,
            "groups": list(groups),
            "targets": list(targets),
            "workers": workers,
            "duration_s": round(elapsed, 3),
            "collected": partition.total,
            "collection_sha256": collection_hash,
            "write_lane": write_lane,
            "executed": total_tests,
            "credited": credited,
            "node_outcomes": observed_nodes,
            "passed": total_passed,
            "skipped": total_skipped,
            "failed": total_failures,
            "errors": total_errors,
            "leftover_databases": list(leftover_dbs),
            "integrity_errors": [message.split(":", 1)[0] for message in integrity_errors],
            "postgres_telemetry": {**asdict(telemetry), **asdict(settings)}
            if telemetry and settings
            else None,
            "lanes": [
                {
                    "label": res.label,
                    "assigned": len(res.node_ids),
                    "returncode": res.returncode,
                    "duration_s": round(res.duration_s, 3),
                    "counts": asdict(res.counts) if res.counts is not None else None,
                }
                for res in results
            ],
        }
        (diagnostics_dir / "summary.json").write_text(
            json.dumps(summary_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if integrity_errors or total_failures > 0 or total_errors > 0:
        for message in integrity_errors:
            print(f"ERROR: {message}", file=sys.stderr, flush=True)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run integration tests with fail-closed serial stack isolation."
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Parallel worker count for isolated-database tests (default: resource-aware, max 4).",
    )
    parser.add_argument(
        "--group",
        action="append",
        choices=ALL_GROUP_NAMES,
        default=None,
        help="Logical WP-00 integration test group(s) to execute.",
    )
    parser.add_argument(
        "--diagnostics-dir",
        type=Path,
        default=None,
        help="Optional directory to write JUnit XMLs and structured JSON summary.",
    )
    parser.add_argument("--write-coverage", type=Path)
    parser.add_argument("--write-lane", choices=WRITE_LANES)
    parser.add_argument(
        "targets",
        nargs="*",
        default=[],
        help="Pytest target paths (default: tests/integration unless --group is given).",
    )
    args = parser.parse_args(argv)
    try:
        workers = resolve_workers(args.workers)
        selected_groups = tuple(args.group or ())
        if selected_groups and args.targets:
            raise ValueError("Specify either --group or explicit targets, not both")
        if selected_groups:
            repo_root = Path(__file__).resolve().parents[1]
            targets: Sequence[str] = resolve_group_targets(selected_groups, repo_root)
        else:
            targets = args.targets or ["tests/integration"]
        return run_suite(
            targets,
            workers,
            groups=selected_groups,
            diagnostics_dir=args.diagnostics_dir,
            write_coverage=args.write_coverage,
            write_lane=args.write_lane,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
