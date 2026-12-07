"""Fail-closed Eureka Quality Gate evaluator for WP-00 L0-L4 verification."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ci_groups import EXPECTED_JOB_LEVELS  # noqa: E402

VALID_CONCLUSIONS = frozenset(
    {
        "success",
        "not_applicable",
        "failure",
        "cancelled",
        "skipped",
        "timed_out",
        "missing",
    }
)


@dataclass(frozen=True)
class JobResult:
    job: str
    conclusion: str
    tested_candidate_sha: str
    source_head_sha: str
    base_sha: str
    event_name: str
    reason: str = ""


@dataclass(frozen=True)
class GateEvaluation:
    passed: bool
    event_name: str
    source_head_sha: str
    base_sha: str
    tested_candidate_sha: str
    head_only: bool
    failures: tuple[str, ...]
    job_statuses: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "event_name": self.event_name,
            "source_head_sha": self.source_head_sha,
            "base_sha": self.base_sha,
            "tested_candidate_sha": self.tested_candidate_sha,
            "head_only": self.head_only,
            "failures": list(self.failures),
            "job_statuses": list(self.job_statuses),
        }

    def to_markdown(self) -> str:
        verdict = "PASS" if self.passed else "FAIL"
        lines = [
            f"## Eureka Quality Gate: {verdict}",
            "",
            f"- Event: `{self.event_name}`",
            f"- `source_head_sha`: `{self.source_head_sha}`",
            f"- `base_sha`: `{self.base_sha}`",
            f"- `tested_candidate_sha`: `{self.tested_candidate_sha}`",
            f"- `head_only`: `{self.head_only}`",
            "",
            "| Job | Level | Planned | Observed | Candidate SHA | Status | Reason |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for row in self.job_statuses:
            lines.append(
                f"| `{row['job']}` | {row['level']} | {row['planned']} | "
                f"{row['observed']} | `{row['tested_candidate_sha']}` | "
                f"{row['verdict']} | {row['reason']} |"
            )
        if self.failures:
            lines.extend(["", "### Failures"])
            for failure in self.failures:
                lines.append(f"- {failure}")
        return "\n".join(lines) + "\n"


def _require_str(mapping: Mapping[str, Any], key: str, label: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is missing non-empty string field {key!r}")
    return value.strip()


def evaluate_gate(
    plan: Mapping[str, Any],
    results: Sequence[Mapping[str, Any]],
    *,
    allow_head_only: bool = False,
    actions_needs: Mapping[str, Any] | None = None,
) -> GateEvaluation:
    """Evaluate all planned L0-L4 jobs fail-closed on a single tested_candidate_sha."""
    failures: list[str] = []
    try:
        event_name = _require_str(plan, "event_name", "plan")
        source_head_sha = _require_str(plan, "source_head_sha", "plan")
        base_sha = _require_str(plan, "base_sha", "plan")
        tested_candidate_sha = _require_str(plan, "tested_candidate_sha", "plan")
    except ValueError as exc:
        return GateEvaluation(
            passed=False,
            event_name=str(plan.get("event_name", "")),
            source_head_sha=str(plan.get("source_head_sha", "")),
            base_sha=str(plan.get("base_sha", "")),
            tested_candidate_sha=str(plan.get("tested_candidate_sha", "")),
            head_only=bool(plan.get("head_only", False)),
            failures=(str(exc),),
            job_statuses=(),
        )

    head_only = bool(plan.get("head_only", False))
    if event_name == "pull_request" and head_only != (source_head_sha == tested_candidate_sha):
        failures.append("PR head-only marker is inconsistent with source and candidate SHAs")
    if head_only and event_name == "pull_request" and not allow_head_only:
        failures.append(
            "PR verification ran as head-only; merge-candidate acceptance is required before merge"
        )

    planned_jobs = plan.get("jobs")
    if not isinstance(planned_jobs, list) or not planned_jobs:
        failures.append("Verification plan contains no jobs")
        planned_jobs = []

    observed_by_job: dict[str, Mapping[str, Any]] = {}
    for entry in results:
        job_name = entry.get("job")
        if not isinstance(job_name, str) or not job_name.strip():
            failures.append("Result entry is missing job name")
            continue
        if job_name in observed_by_job:
            failures.append(f"Duplicate result entry for job {job_name!r}")
            continue
        observed_by_job[job_name] = entry

    planned_names: set[str] = set()
    statuses: list[dict[str, str]] = []

    for item in planned_jobs:
        if not isinstance(item, Mapping):
            failures.append("Invalid job entry in verification plan")
            continue
        job = str(item.get("job", "")).strip()
        level = str(item.get("level", "")).strip()
        requirement = str(item.get("requirement", "")).strip()
        plan_reason = str(item.get("reason", "")).strip()
        if not job or requirement not in {"REQUIRED", "NOT_APPLICABLE"}:
            failures.append(f"Malformed plan entry for job {job!r}")
            continue
        if job in planned_names:
            failures.append(f"Duplicate planned job {job!r}")
        if job not in EXPECTED_JOB_LEVELS or EXPECTED_JOB_LEVELS[job] != level:
            failures.append(f"Unknown job or incorrect level: {job!r} at {level!r}")
        planned_names.add(job)

        observed = observed_by_job.get(job)
        if observed is None:
            failures.append(f"{job}: missing result (planned {requirement})")
            statuses.append(
                {
                    "job": job,
                    "level": level,
                    "planned": requirement,
                    "observed": "missing",
                    "tested_candidate_sha": "",
                    "verdict": "FAIL",
                    "reason": "missing_result",
                }
            )
            continue

        conclusion = str(observed.get("conclusion", "")).strip().lower()
        obs_tested = str(observed.get("tested_candidate_sha", "")).strip()
        obs_source = str(observed.get("source_head_sha", "")).strip()
        obs_base = str(observed.get("base_sha", "")).strip()
        obs_reason = str(observed.get("reason", "")).strip() or plan_reason

        job_errors: list[str] = []
        if observed.get("event_name") != event_name:
            job_errors.append("event_name mismatch")
        if conclusion not in VALID_CONCLUSIONS:
            job_errors.append(f"unknown conclusion {conclusion!r}")
        if obs_tested != tested_candidate_sha:
            job_errors.append(
                f"tested_candidate_sha mismatch ({obs_tested!r} != {tested_candidate_sha!r})"
            )
        if obs_source != source_head_sha:
            job_errors.append(f"source_head_sha mismatch ({obs_source!r} != {source_head_sha!r})")
        if obs_base != base_sha:
            job_errors.append(f"base_sha mismatch ({obs_base!r} != {base_sha!r})")

        if requirement == "REQUIRED":
            if conclusion != "success":
                job_errors.append(f"required job concluded {conclusion!r} instead of 'success'")
        else:
            if conclusion == "not_applicable":
                if not obs_reason:
                    job_errors.append("NOT_APPLICABLE job is missing classification reason")
            elif conclusion == "success":
                # Executing a superset check and succeeding is safe, provided SHAs match.
                pass
            else:
                job_errors.append(
                    f"NOT_APPLICABLE job had unexpected conclusion {conclusion!r} "
                    "(must emit explicit 'not_applicable' with reason)"
                )

        if job_errors:
            failures.append(f"{job}: " + "; ".join(job_errors))
            verdict = "FAIL"
        elif requirement == "NOT_APPLICABLE" and conclusion == "not_applicable":
            verdict = "NOT_APPLICABLE"
        else:
            verdict = "PASS"

        statuses.append(
            {
                "job": job,
                "level": level,
                "planned": requirement,
                "observed": conclusion,
                "tested_candidate_sha": obs_tested,
                "verdict": verdict,
                "reason": obs_reason,
            }
        )

    for missing_job in sorted(EXPECTED_JOB_LEVELS.keys() - planned_names):
        failures.append(f"Verification plan is missing {missing_job!r}")
    for extra_job in sorted(observed_by_job.keys() - planned_names):
        failures.append(f"Unexpected unplanned job {extra_job!r}")

    if actions_needs is not None:
        components_required = any(
            row["planned"] == "REQUIRED" and row["level"] in {"L1", "L3", "L4"} for row in statuses
        )
        requirements = {row["job"]: row["planned"] for row in statuses}
        for name in ("plan", "contracts", "python", "web", "components", "compose"):
            expected = "skipped" if name == "components" and not components_required else "success"
            if name in {"python", "web"} and requirements.get("l0-" + name) == "NOT_APPLICABLE":
                expected = "skipped"
            observed_status = actions_needs.get(name, {}).get("result")
            if observed_status != expected:
                failures.append(
                    f"Actions job {name}: observed {observed_status!r}, expected {expected}"
                )

    return GateEvaluation(
        passed=not failures,
        event_name=event_name,
        source_head_sha=source_head_sha,
        base_sha=base_sha,
        tested_candidate_sha=tested_candidate_sha,
        head_only=head_only,
        failures=tuple(failures),
        job_statuses=tuple(statuses),
    )


def _load_results(paths: Sequence[Path]) -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = []
    for path in paths:
        if path.is_dir():
            for file_path in sorted(path.glob("*.json")):
                payload = json.loads(file_path.read_text(encoding="utf-8"))
                if isinstance(payload, list):
                    loaded.extend(payload)
                elif isinstance(payload, dict):
                    loaded.append(payload)
        else:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                loaded.extend(payload)
            elif isinstance(payload, dict):
                loaded.append(payload)
    return loaded


def write_job_result(path: Path, result: JobResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(result), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    record = subparsers.add_parser("record", help="Write one job result JSON record.")
    record.add_argument("--output", type=Path, required=True)
    record.add_argument("--job", required=True)
    record.add_argument("--conclusion", required=True)
    record.add_argument("--tested-candidate-sha", required=True)
    record.add_argument("--source-head-sha", required=True)
    record.add_argument("--base-sha", required=True)
    record.add_argument("--event-name", required=True)
    record.add_argument("--reason", default="")

    evaluate = subparsers.add_parser("evaluate", help="Evaluate plan and collected job results.")
    evaluate.add_argument("--actions-needs", type=Path)
    evaluate.add_argument("--plan", type=Path, required=True)
    evaluate.add_argument("--results", type=Path, nargs="+", required=True)
    evaluate.add_argument("--allow-head-only", action="store_true")
    evaluate.add_argument("--output-json", type=Path, default=None)
    evaluate.add_argument("--summary-markdown", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.command == "record":
        write_job_result(
            args.output,
            JobResult(
                job=args.job,
                conclusion=args.conclusion.strip().lower(),
                tested_candidate_sha=args.tested_candidate_sha,
                source_head_sha=args.source_head_sha,
                base_sha=args.base_sha,
                event_name=args.event_name,
                reason=args.reason,
            ),
        )
        return 0

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    results = _load_results(args.results)
    needs = json.loads(args.actions_needs.read_text()) if args.actions_needs else None
    evaluation = evaluate_gate(
        plan, results, allow_head_only=args.allow_head_only, actions_needs=needs
    )
    rendered_json = json.dumps(evaluation.to_dict(), indent=2, sort_keys=True)
    markdown = evaluation.to_markdown()

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered_json + "\n", encoding="utf-8")
    if args.summary_markdown is not None:
        args.summary_markdown.parent.mkdir(parents=True, exist_ok=True)
        with args.summary_markdown.open("a", encoding="utf-8") as handle:
            handle.write(markdown)

    print(markdown)
    if not evaluation.passed:
        print("Eureka Quality Gate FAILED.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
