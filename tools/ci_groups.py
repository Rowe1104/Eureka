"""Authoritative mapping of Eureka integration tests to WP-00 L1/L2 logical groups."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

INTEGRATION_ROOT = Path("tests/integration")

# Every tests/integration/test_*.py file must appear in exactly one primary group.
# Shared support modules (conftest.py, *_support.py, synthetic_*.py) are helpers, not test files.
INTEGRATION_GROUPS: dict[str, tuple[str, ...]] = {
    "kernel-authority": (
        "tests/integration/test_authority.py",
        "tests/integration/test_workflow.py",
        "tests/integration/test_budget.py",
        "tests/integration/test_events.py",
        "tests/integration/test_decisions.py",
        "tests/integration/test_decision_service.py",
        "tests/integration/test_lease_recovery.py",
        "tests/integration/test_execution.py",
        "tests/integration/test_sessions.py",
    ),
    "storage-migration-recovery": (
        "tests/integration/test_materials.py",
        "tests/integration/test_migration_heads.py",
        "tests/integration/test_method_strategy_migration.py",
        "tests/integration/test_disaster_recovery.py",
        "tests/integration/test_recovery_service.py",
    ),
    "agent-execution": (
        "tests/integration/test_agent_onboarding.py",
        "tests/integration/test_arp.py",
        "tests/integration/test_executors.py",
        "tests/integration/test_offline_model.py",
        "tests/integration/test_executor_resources.py",
    ),
    "research-evidence": (
        "tests/integration/test_agenda.py",
        "tests/integration/test_research.py",
        "tests/integration/test_research_foundation.py",
        "tests/integration/test_counter_intervention.py",
        "tests/integration/test_agenda_counter.py",
        "tests/integration/test_agenda_counter_scenarios.py",
        "tests/integration/test_agenda_cycles.py",
        "tests/integration/test_agenda_rounds.py",
        "tests/integration/test_bounded_host.py",
        "tests/integration/test_claims.py",
        "tests/integration/test_research_reads.py",
        "tests/integration/test_protocol_replacement.py",
        "tests/integration/test_confirmation.py",
        "tests/integration/test_synthetic_acceptance.py",
        "tests/integration/test_private_methods.py",
        "tests/integration/test_strategy_versioning.py",
        "tests/integration/test_publications.py",
    ),
    "web-workspace": ("tests/integration/test_web_workspace.py",),
    "system-acceptance": ("tests/integration/test_compose.py",),
}

L1_COMPONENT_GROUPS: tuple[str, ...] = (
    "kernel-authority",
    "storage-migration-recovery",
    "agent-execution",
    "research-evidence",
    "web-workspace",
)

ALL_GROUP_NAMES: tuple[str, ...] = tuple(INTEGRATION_GROUPS.keys())

JobLevel = Literal["L0", "L1", "L2", "L3", "L4"]

L0_JOBS: tuple[str, ...] = ("l0-contracts", "l0-python", "l0-web")
L1_JOB_BY_GROUP: dict[str, str] = {group: f"l1-{group}" for group in L1_COMPONENT_GROUPS}
L2_JOB = "l2-system-acceptance"
L3_JOB = "l3-scientific-validation"
L4_JOB = "l4-long-running-validation"

EXPECTED_JOB_LEVELS: dict[str, JobLevel] = {
    **{job: "L0" for job in L0_JOBS},
    **{job: "L1" for job in L1_JOB_BY_GROUP.values()},
    L2_JOB: "L2",
    L3_JOB: "L3",
    L4_JOB: "L4",
}

# Multi-database backup/restore tests invoke pg_dump + psql --single-transaction
# across multiple databases and can exhaust PostgreSQL's shared lock table when
# overlapped with multiple concurrent full-Alembic-upgrade shards.
LOCK_HEAVY_TEST_FILES: frozenset[str] = frozenset(
    {
        "tests/integration/test_disaster_recovery.py",
    }
)


def _normalize(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def file_to_group_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for group, files in INTEGRATION_GROUPS.items():
        for raw_path in files:
            normalized = _normalize(raw_path)
            if normalized in mapping:
                raise ValueError(
                    f"Integration test file {normalized!r} mapped to multiple groups: "
                    f"{mapping[normalized]!r} and {group!r}"
                )
            mapping[normalized] = group
    return mapping


def discover_integration_test_files(repo_root: Path) -> tuple[str, ...]:
    directory = repo_root / INTEGRATION_ROOT
    if not directory.is_dir():
        raise ValueError(f"Integration directory does not exist: {directory}")
    return tuple(
        sorted(_normalize(str(path.relative_to(repo_root))) for path in directory.glob("test_*.py"))
    )


def validate_group_registry(repo_root: Path) -> dict[str, str]:
    """Fail closed unless every integration test file belongs to exactly one primary group."""
    mapping = file_to_group_map()
    discovered = set(discover_integration_test_files(repo_root))
    registered = set(mapping.keys())
    unmapped = sorted(discovered - registered)
    missing = sorted(registered - discovered)
    errors: list[str] = []
    if unmapped:
        errors.append(f"Unmapped integration test files: {', '.join(unmapped)}")
    if missing:
        errors.append(f"Registered integration test files missing on disk: {', '.join(missing)}")
    if errors:
        raise ValueError("; ".join(errors))
    return mapping


def resolve_group_targets(groups: Sequence[str], repo_root: Path) -> tuple[str, ...]:
    """Resolve one or more logical group names to deterministic pytest file targets."""
    if not groups:
        raise ValueError("At least one integration group must be specified")
    validate_group_registry(repo_root)
    targets: list[str] = []
    seen: set[str] = set()
    for group in groups:
        if group not in INTEGRATION_GROUPS:
            valid = ", ".join(ALL_GROUP_NAMES)
            raise ValueError(f"Unknown integration group {group!r}; valid groups: {valid}")
        for target in INTEGRATION_GROUPS[group]:
            if target not in seen:
                seen.add(target)
                targets.append(target)
    return tuple(targets)


def group_for_path(path: str) -> str | None:
    return file_to_group_map().get(_normalize(path))
