"""Run integration tests with fail-closed serial stack isolation and parallel DB shards."""

from __future__ import annotations

import argparse
import inspect
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

import pytest

STACK_FIXTURES = frozenset({"phase", "connection", "s3"})
MAX_DEFAULT_WORKERS = 6
VALID_PHASES = frozenset({"empty", "write", "persisted"})
PHASE_SKIP_ISOLATED = frozenset({"empty", "persisted"})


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


def default_workers() -> int:
    cpus = os.cpu_count() or 1
    return max(1, min(MAX_DEFAULT_WORKERS, (cpus * 3 + 1) // 2))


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
    started = monotonic()
    completed = subprocess.run(
        command,
        cwd=cwd,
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


def run_suite(
    targets: Sequence[str],
    workers: int,
    extra_args: Sequence[str] = (),
) -> int:
    started = monotonic()
    phase, run_isolated = resolve_phase(os.environ.get("EUREKA_SMOKE_PHASE"))
    partition = collect_partition(targets)
    planned_isolated = partition.isolated if run_isolated else ()
    skipped_isolated = 0 if run_isolated else len(partition.isolated)
    shards = build_shards(planned_isolated, workers)
    expected_tests = len(partition.serial) + len(planned_isolated)
    if run_isolated:
        print(
            f"Integration plan (phase={phase}): {partition.total} collected "
            f"({len(partition.serial)} serial stack, "
            f"{len(planned_isolated)} isolated across {len(shards)} worker(s))",
            flush=True,
        )
    else:
        print(
            f"Integration plan (phase={phase}): {partition.total} collected "
            f"({len(partition.serial)} serial stack to execute, "
            f"{skipped_isolated} isolated skipped as phase-invariant)",
            flush=True,
        )

    results: list[GroupResult] = []
    with tempfile.TemporaryDirectory(prefix="eureka-integration-") as tmpdir:
        tmp = Path(tmpdir)
        if partition.serial:
            serial_result = run_pytest_group(
                "serial",
                partition.serial,
                tmp / "serial.xml",
                cwd=partition.rootdir,
                extra_args=extra_args,
            )
            _print_result(serial_result)
            results.append(serial_result)
            if shards and (
                serial_result.returncode != 0
                or serial_result.counts is None
                or serial_result.counts.tests != len(partition.serial)
                or serial_result.counts.failures != 0
                or serial_result.counts.errors != 0
            ):
                print("Serial stack lane failed; aborting before parallel shards.", flush=True)
                return 1

        if len(shards) == 1:
            shard_result = run_pytest_group(
                "shard 1/1",
                shards[0],
                tmp / "shard-1.xml",
                cwd=partition.rootdir,
                extra_args=extra_args,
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
                    )
                    for index, shard in enumerate(shards, start=1)
                ]
                for future in as_completed(futures):
                    shard_result = future.result()
                    _print_result(shard_result)
                    results.append(shard_result)

    elapsed = monotonic() - started
    total_tests = 0
    total_failures = 0
    total_errors = 0
    total_skipped = 0
    integrity_errors: list[str] = []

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

    total_passed = total_tests - total_failures - total_errors - total_skipped
    if run_isolated:
        print(
            f"Integration summary (phase={phase}): {total_tests}/{partition.total} executed "
            f"({len(partition.serial)} serial, {len(planned_isolated)} isolated across "
            f"{len(shards)} worker(s)), {total_passed} passed, {total_skipped} skipped, "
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
        help="Parallel worker count for isolated-database tests (default: auto, max 6).",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        default=["tests/integration"],
        help="Pytest target paths (default: tests/integration).",
    )
    args = parser.parse_args(argv)
    try:
        workers = resolve_workers(args.workers)
        return run_suite(args.targets, workers)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
