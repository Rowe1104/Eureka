"""Single authoritative change-impact classifier for WP-00 L0-L4 CI verification."""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ci_groups import (  # noqa: E402
    L0_JOBS,
    L1_COMPONENT_GROUPS,
    L1_JOB_BY_GROUP,
    L2_JOB,
    L3_JOB,
    L4_JOB,
    group_for_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

JobRequirement = Literal["REQUIRED", "NOT_APPLICABLE"]

RESEARCH_EVIDENCE_MODULES: tuple[str, ...] = (
    "src/eureka/research_sdk/*",
    "src/eureka/synthetic_proposer.py",
    "src/eureka/rescore_margin_proposer.py",
    "src/eureka/proposal_quality.py",
    "src/eureka/private_study.py",
    "src/eureka/private_study_setup.py",
    "src/eureka/strategy_trial.py",
    "src/eureka/research_reads.py",
    "src/eureka/dare/postgres_research.py",
    "src/eureka/dare/postgres_claims.py",
    "src/eureka/dare/postgres_confirmation.py",
    "src/eureka/dare/postgres_decisions.py",
    "src/eureka/dare/postgres_decision_pool.py",
    "src/eureka/dare/postgres_methods.py",
    "src/eureka/dare/postgres_strategies.py",
    "src/eureka/dare/postgres_publications.py",
    "src/eureka/dare/method_store.py",
    "src/eureka/dare/method_views.py",
    "src/eureka/dare/research_views.py",
    "src/eureka/dare/domain/research.py",
    "src/eureka/dare/domain/claims.py",
    "src/eureka/dare/domain/decision.py",
)

AGENT_EXECUTION_MODULES: tuple[str, ...] = (
    "src/eureka/arp*.py",
    "src/eureka/executors.py",
    "src/eureka/executor_limits.py",
    "src/eureka/offline_model.py",
    "src/eureka/paired_counter.py",
    "src/eureka/participate.html",
    "src/eureka/join.md",
    "src/eureka/dare/arp*.py",
    "src/eureka/dare/executor_resources.py",
    "src/eureka/dare/controlled_world.py",
    "src/eureka/dare/session_store.py",
    "src/eureka/dare/postgres_sessions.py",
    "src/eureka/dare/domain/sessions.py",
)

STORAGE_RECOVERY_MODULES: tuple[str, ...] = (
    "src/eureka/material_buckets.py",
    "src/eureka/disaster_recovery.py",
    "src/eureka/paired_backup.py",
    "src/eureka/deny_ledger.py",
    "src/eureka/recovery.py",
    "src/eureka/dare/materials.py",
    "src/eureka/dare/postgres_materials.py",
    "src/eureka/dare/postgres_recovery.py",
    "src/eureka/dare/domain/materials.py",
)

KERNEL_RUNTIME_MODULES: tuple[str, ...] = (
    "src/eureka/__init__.py",
    "src/eureka/api.py",
    "src/eureka/worker.py",
    "src/eureka/governance.py",
    "src/eureka/private_runtime.py",
    "src/eureka/private_bootstrap.py",
    "src/eureka/private_config.py",
    "src/eureka/deployment_metadata.py",
    "src/eureka/environment_isolation.py",
    "src/eureka/dare/*",
)

INFRA_MIGRATION_PATTERNS: tuple[str, ...] = (
    "migrations/*",
    "alembic.ini",
    "Dockerfile",
    "compose*.yaml",
    ".env*.example",
    ".dockerignore",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    ".node-version",
)


@dataclass(frozen=True)
class JobPlan:
    job: str
    level: Literal["L0", "L1", "L2", "L3", "L4"]
    requirement: JobRequirement
    reason: str
    group: str | None = None


@dataclass(frozen=True)
class VerificationPlan:
    schema_version: str
    event_name: str
    source_head_sha: str
    base_sha: str
    tested_candidate_sha: str
    head_only: bool
    changed_files: tuple[str, ...]
    l2_paths: tuple[str, ...]
    matched_rules: tuple[str, ...]
    unrecognized_files: tuple[str, ...]
    fail_closed: bool
    fail_closed_reason: str | None
    jobs: tuple[JobPlan, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "event_name": self.event_name,
            "source_head_sha": self.source_head_sha,
            "base_sha": self.base_sha,
            "tested_candidate_sha": self.tested_candidate_sha,
            "head_only": self.head_only,
            "changed_files": list(self.changed_files),
            "matched_rules": list(self.matched_rules),
            "l2_paths": list(self.l2_paths),
            "unrecognized_files": list(self.unrecognized_files),
            "fail_closed": self.fail_closed,
            "fail_closed_reason": self.fail_closed_reason,
            "jobs": [asdict(job) for job in self.jobs],
        }


def _normalize(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _matches_any(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


# These Markdown tables are parsed by check_contracts.check_design.
DESIGN_INPUTS = {
    "docs/standards/06-测试用例.md",
    "docs/standards/15-开发任务计划.md",
    "docs/standards/18-系统架构不变量规范.md",
    "docs/standards/19-核心业务交互时序设计.md",
    "docs/standards/20-系统风险分析与FMEA.md",
}

# Reviewed display inputs served by the Studio image. Routing, private HTTP,
# package/build configuration and new unreviewed modules retain full L2.
STUDIO_DISPLAY = {
    "apps/web/app/workspace.css",
    "apps/web/app/observatory.css",
    "apps/web/app/presentation.tsx",
}


def is_static_doc(path: str) -> bool:
    if path in {"README.md", "AGENTS.md", "docs/research-protocols/README.md"}:
        return True
    if path.startswith("docs/research-protocols/"):
        return False
    return path.startswith("docs/") and path.endswith((".md", ".png")) and path not in DESIGN_INPUTS


def _is_contract_or_protocol(path: str) -> bool:
    if path.startswith("docs/standards/contracts/") or path.startswith("docs/research-protocols/"):
        return True
    if path.startswith("docs/") and path.endswith((".json", ".yaml", ".yml")):
        return True
    return False


def classify_changes(
    changed_files: Sequence[str] | None,
    *,
    event_name: str,
    source_head_sha: str,
    base_sha: str,
    tested_candidate_sha: str,
    head_only: bool = False,
    diff_error: str | None = None,
) -> VerificationPlan:
    """Classify changed paths into a deterministic L0-L4 verification plan.

    Fails closed (running full applicable L0+L1+L2+L3) when diff acquisition fails,
    the diff is empty, or any changed path is unrecognized.
    """
    for label, value in (
        ("source_head_sha", source_head_sha),
        ("base_sha", base_sha),
        ("tested_candidate_sha", tested_candidate_sha),
    ):
        if not value or not value.strip():
            raise ValueError(f"{label} must be a non-empty commit SHA")

    normalized = tuple(sorted({_normalize(item) for item in (changed_files or ()) if item.strip()}))
    matched_rules: set[str] = set()
    unrecognized: list[str] = []
    l1_groups: dict[str, set[str]] = {}
    l2_paths: set[str] = set()
    l2_reasons: set[str] = set()
    l3_reasons: set[str] = set()
    fail_closed_reason: str | None = None

    def require_l1(group: str, rule: str) -> None:
        l1_groups.setdefault(group, set()).add(rule)

    def require_all_l1(rule: str) -> None:
        for group in L1_COMPONENT_GROUPS:
            require_l1(group, rule)

    def require_l2(path: str, reason: str) -> None:
        l2_paths.add(path)
        l2_reasons.add(reason)

    if diff_error:
        fail_closed_reason = f"diff_error:{diff_error}"
    elif not normalized:
        fail_closed_reason = "empty_diff"
    else:
        for path in normalized:
            if is_static_doc(path):
                matched_rules.add("static-docs")
                continue

            if path in DESIGN_INPUTS:
                matched_rules.add("design-tables")
                continue

            if path == "apps/web/tests/web.test.mjs":
                matched_rules.add("web-tests")
                continue

            if _is_contract_or_protocol(path):
                matched_rules.add("contracts-or-protocols")
                require_l1("kernel-authority", "contracts-or-protocols")
                require_l1("agent-execution", "contracts-or-protocols")
                require_l1("research-evidence", "contracts-or-protocols")
                require_l2(path, "runtime-contract-or-protocol")
                if path.startswith("docs/research-protocols/"):
                    l3_reasons.add("frozen-research-protocol")
                continue

            if path.startswith("apps/web/") or path == "src/eureka/web_workspace.py":
                matched_rules.add("studio-display" if path in STUDIO_DISPLAY else "web-studio")
                require_l1("web-workspace", "web-studio")
                require_l2(path, "web-studio")
                continue

            if _matches_any(path, INFRA_MIGRATION_PATTERNS):
                matched_rules.add("infra-or-migrations")
                if path.startswith("migrations/") or path == "alembic.ini":
                    require_l1("storage-migration-recovery", "migrations")
                    require_l1("kernel-authority", "migrations")
                    require_l2(path, "migrations")
                else:
                    require_all_l1("runtime-infra-or-dependencies")
                    require_l2(path, "runtime-infra-or-dependencies")
                    l3_reasons.add("runtime-infra-or-dependencies")
                continue

            if _matches_any(path, RESEARCH_EVIDENCE_MODULES):
                matched_rules.add("research-evidence-code")
                require_l1("research-evidence", "research-evidence-code")
                if path.startswith("src/eureka/dare/"):
                    require_l1("kernel-authority", "research-evidence-dare")
                require_l2(path, "research-evidence-code")
                l3_reasons.add("research-evidence-code")
                continue

            if _matches_any(path, AGENT_EXECUTION_MODULES):
                matched_rules.add("agent-execution-code")
                require_l1("agent-execution", "agent-execution-code")
                require_l1("kernel-authority", "agent-execution-code")
                require_l2(path, "agent-execution-code")
                continue

            if _matches_any(path, STORAGE_RECOVERY_MODULES):
                matched_rules.add("storage-recovery-code")
                require_l1("storage-migration-recovery", "storage-recovery-code")
                require_l1("kernel-authority", "storage-recovery-code")
                require_l2(path, "storage-recovery-code")
                continue

            if _matches_any(path, KERNEL_RUNTIME_MODULES):
                matched_rules.add("dare-kernel-or-runtime")
                require_all_l1("dare-kernel-or-runtime")
                require_l2(path, "dare-kernel-or-runtime")
                continue

            if path.startswith(".github/workflows/") or path.startswith("tools/"):
                matched_rules.add("ci-workflows-or-tools")
                require_all_l1("ci-workflows-or-tools")
                require_l2(path, "ci-workflows-or-tools")
                l3_reasons.add("ci-workflows-or-tools")
                continue

            if path.startswith("tests/integration/"):
                matched_rules.add("integration-tests")
                group = group_for_path(path)
                if group is None:
                    # Shared integration fixtures/helpers affect all integration groups and L2.
                    require_all_l1("integration-shared-support")
                    require_l2(path, "integration-shared-support")
                elif group == "system-acceptance":
                    require_l2(path, "system-acceptance-test")
                else:
                    require_l1(group, "integration-test-group")
                    if group == "research-evidence":
                        l3_reasons.add("research-evidence-integration-test")
                    if group in {"storage-migration-recovery", "web-workspace"}:
                        require_l2(path, f"{group}-integration-test")
                continue

            if path.startswith("tests/unit/") or path.startswith("tests/architecture/"):
                matched_rules.add("unit-or-architecture-tests")
                if any(
                    token in path
                    for token in (
                        "proposal_quality",
                        "synthetic_proposer",
                        "research_sdk",
                        "private_visibility",
                        "failure_record",
                    )
                ):
                    l3_reasons.add("scientific-unit-test")
                if any(
                    token in path
                    for token in (
                        "run_integration",
                        "ci_",
                        "compose_impact",
                        "change_impact",
                        "quality_gate",
                    )
                ):
                    require_all_l1("ci-gate-self-test")
                    require_l2(path, "ci-gate-self-test")
                continue

            if path in {".gitignore", ".gitattributes"}:
                matched_rules.add("repo-metadata")
                continue

            unrecognized.append(path)

    if unrecognized:
        fail_closed_reason = f"unrecognized_paths:{','.join(unrecognized)}"

    fail_closed = fail_closed_reason is not None
    if fail_closed:
        matched_rules.add("fail-closed")
        require_all_l1(fail_closed_reason or "fail-closed")
        l2_reasons.add(fail_closed_reason or "fail-closed")
        l3_reasons.add(fail_closed_reason or "fail-closed")

    docs_only = not fail_closed and matched_rules <= {"static-docs", "design-tables"}
    default_na_reason = "docs_only_change" if docs_only else "no_impacted_paths_for_job"
    scoped = (
        not fail_closed
        and matched_rules
        <= {
            "static-docs",
            "design-tables",
            "web-tests",
            "studio-display",
            "unit-or-architecture-tests",
        }
        and "ci-gate-self-test" not in l2_reasons
    )
    l0_required = set(L0_JOBS)
    if scoped:
        if "unit-or-architecture-tests" not in matched_rules:
            l0_required.remove("l0-python")
        if matched_rules.isdisjoint({"web-tests", "studio-display"}):
            l0_required.remove("l0-web")
    jobs = [
        JobPlan(job=job, level="L0", requirement="REQUIRED", reason="applicable static quality")
        if job in l0_required
        else JobPlan(job=job, level="L0", requirement="NOT_APPLICABLE", reason=default_na_reason)
        for job in L0_JOBS
    ]

    for group in L1_COMPONENT_GROUPS:
        job_name = L1_JOB_BY_GROUP[group]
        if group in l1_groups:
            jobs.append(
                JobPlan(
                    job=job_name,
                    level="L1",
                    requirement="REQUIRED",
                    group=group,
                    reason="matched:" + ",".join(sorted(l1_groups[group])),
                )
            )
        else:
            jobs.append(
                JobPlan(
                    job=job_name,
                    level="L1",
                    requirement="NOT_APPLICABLE",
                    group=group,
                    reason=default_na_reason,
                )
            )

    if l2_reasons:
        jobs.append(
            JobPlan(
                job=L2_JOB,
                level="L2",
                requirement="REQUIRED",
                group="system-acceptance",
                reason="matched:" + ",".join(sorted(l2_reasons)),
            )
        )
    else:
        jobs.append(
            JobPlan(
                job=L2_JOB,
                level="L2",
                requirement="NOT_APPLICABLE",
                group="system-acceptance",
                reason=default_na_reason,
            )
        )

    if l3_reasons:
        jobs.append(
            JobPlan(
                job=L3_JOB,
                level="L3",
                requirement="REQUIRED",
                reason="matched:" + ",".join(sorted(l3_reasons)),
            )
        )
    else:
        jobs.append(
            JobPlan(
                job=L3_JOB,
                level="L3",
                requirement="NOT_APPLICABLE",
                reason=default_na_reason,
            )
        )

    jobs.append(
        JobPlan(
            job=L4_JOB,
            level="L4",
            requirement="NOT_APPLICABLE",
            reason="manual_or_scheduled_only",
        )
    )

    return VerificationPlan(
        schema_version="1.0",
        event_name=event_name,
        source_head_sha=source_head_sha,
        base_sha=base_sha,
        tested_candidate_sha=tested_candidate_sha,
        head_only=head_only
        or (event_name == "pull_request" and tested_candidate_sha == source_head_sha),
        changed_files=normalized,
        l2_paths=tuple(sorted(l2_paths)),
        matched_rules=tuple(sorted(matched_rules)),
        unrecognized_files=tuple(sorted(unrecognized)),
        fail_closed=fail_closed,
        fail_closed_reason=fail_closed_reason,
        jobs=tuple(jobs),
    )


def git_changed_files(base_sha: str, target_sha: str, repo_root: Path = REPO_ROOT) -> list[str]:
    completed = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            f"{base_sha}...{target_sha}",
        ],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip() or "git diff failed"
        raise RuntimeError(detail)
    raw = completed.stdout.decode("utf-8", errors="strict")
    return [entry for entry in raw.split("\0") if entry]


def git_rev_parse(rev: str, repo_root: Path = REPO_ROOT) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "--verify", f"{rev}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"Cannot resolve revision {rev!r}")
    return completed.stdout.strip()


def write_github_outputs(plan: VerificationPlan, output_path: Path) -> None:
    by_job = {entry.job: entry for entry in plan.jobs}
    required_l1 = [
        entry.group
        for entry in plan.jobs
        if entry.level == "L1" and entry.requirement == "REQUIRED" and entry.group is not None
    ]
    lines = [
        f"source_head_sha={plan.source_head_sha}",
        f"base_sha={plan.base_sha}",
        f"tested_candidate_sha={plan.tested_candidate_sha}",
        f"head_only={'true' if plan.head_only else 'false'}",
        f"fail_closed={'true' if plan.fail_closed else 'false'}",
        f"run_l1={'true' if required_l1 else 'false'}",
        f"l1_groups_json={json.dumps(required_l1)}",
        f"run_l2={'true' if by_job[L2_JOB].requirement == 'REQUIRED' else 'false'}",
        f"l2_reason={by_job[L2_JOB].reason}",
        f"run_l3={'true' if by_job[L3_JOB].requirement == 'REQUIRED' else 'false'}",
        f"l3_reason={by_job[L3_JOB].reason}",
    ]
    for group, job_name in L1_JOB_BY_GROUP.items():
        key = group.replace("-", "_")
        req = by_job[job_name].requirement == "REQUIRED"
        lines.append(f"run_l1_{key}={'true' if req else 'false'}")
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", default="pull_request")
    parser.add_argument("--source-head-sha", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--tested-candidate-sha", default="")
    parser.add_argument("--head-only", action="store_true")
    parser.add_argument("--changed-file", action="append", default=None)
    parser.add_argument("--changed-files-file", type=Path, default=None)
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    tested_sha = args.tested_candidate_sha or git_rev_parse("HEAD")
    source_sha = args.source_head_sha or tested_sha
    base_sha = args.base_sha
    diff_error: str | None = None
    changed: list[str] | None = None

    if args.changed_file is not None or args.changed_files_file is not None:
        changed = list(args.changed_file or [])
        if args.changed_files_file is not None:
            changed.extend(
                line.strip()
                for line in args.changed_files_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        if not base_sha:
            base_sha = tested_sha
    elif not base_sha:
        base_sha = "UNAVAILABLE"
        diff_error = "missing_base_sha"
    else:
        try:
            changed = git_changed_files(base_sha, tested_sha)
        except RuntimeError as exc:
            diff_error = str(exc)

    plan = classify_changes(
        changed,
        event_name=args.event_name,
        source_head_sha=source_sha,
        base_sha=base_sha,
        tested_candidate_sha=tested_sha,
        head_only=args.head_only,
        diff_error=diff_error,
    )
    rendered = json.dumps(plan.to_dict(), indent=2, sort_keys=True)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    if args.github_output is not None:
        write_github_outputs(plan, args.github_output)
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
