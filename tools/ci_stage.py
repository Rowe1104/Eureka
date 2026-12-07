"""Plan a candidate once and collect explicit CI receipts from its executing jobs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from change_impact import classify_changes, git_changed_files, git_rev_parse
from ci_groups import L1_JOB_BY_GROUP, L3_JOB, L4_JOB
from quality_gate import JobResult, write_job_result


def identity() -> dict[str, str]:
    actual = git_rev_parse("HEAD")
    event = os.environ["GITHUB_EVENT_NAME"]
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if actual != os.environ["GITHUB_SHA"]:
        raise ValueError("Runner checkout differs from the event candidate")
    if event == "pull_request":
        pr = payload["pull_request"]
        source, base = pr["head"]["sha"], pr["base"]["sha"]
        if git_rev_parse("HEAD^1") != base or git_rev_parse("HEAD^2") != source:
            raise ValueError("Candidate parents differ from the PR base and source")
    elif event == "workflow_dispatch":
        source = actual
        base = git_rev_parse("HEAD^1")
    else:
        raise ValueError(f"Unsupported CI event {event!r}")
    return dict(
        event_name=event, tested_candidate_sha=actual, source_head_sha=source, base_sha=base
    )


def plan_candidate(output: Path, github_output: Path, long_run: bool) -> None:
    ids = identity()
    manual = ids["event_name"] == "workflow_dispatch"
    if long_run and (not manual or os.environ["GITHUB_REF"] != "refs/heads/main"):
        raise ValueError("Bounded long-running validation requires a manual run on main")
    files: list[str] = []
    error = None
    try:
        files = git_changed_files(ids["base_sha"], ids["tested_candidate_sha"])
    except (RuntimeError, UnicodeError):
        error = "diff_unavailable"
    plan = classify_changes(files, **ids, diff_error="manual_full_validation" if manual else error)
    data = plan.to_dict()
    required = {j.job for j in plan.jobs if j.requirement == "REQUIRED"}
    if long_run:
        required.add(L4_JOB)
    receipts = output / "na"
    receipts.mkdir(parents=True)
    for entry in data["jobs"]:
        if entry["job"] == L4_JOB and long_run:
            entry.update(requirement="REQUIRED", reason="manual_bounded_synthetic")
        if entry["job"] not in required:
            write_job_result(
                receipts / (entry["job"] + ".json"),
                JobResult(
                    job=entry["job"], conclusion="not_applicable", reason=entry["reason"], **ids
                ),
            )
    (output / "plan.json").write_text(json.dumps(data, indent=2) + "\n")
    components = [j for j in (*L1_JOB_BY_GROUP.values(), L3_JOB, L4_JOB) if j in required]
    with github_output.open("a") as handle:
        print("components=" + json.dumps(components), file=handle)
        print("run_components=" + str(bool(components)).lower(), file=handle)
        print("run_l2=" + str("l2-system-acceptance" in required).lower(), file=handle)


def verify_compose(receipts: Path, ids: dict[str, str]) -> None:
    required = os.environ["RUN_L2"]
    result = os.environ["PARTS_RESULT"]
    if os.environ["PLAN_RESULT"] != "success" or required not in {"true", "false"}:
        raise ValueError("Missing successful L2 plan")
    if required == "false":
        if result != "skipped":
            raise ValueError("Unexpected Compose result for inapplicable L2")
        return
    lanes = {"parallel": {"science", "phases"}, "serial": {"all"}}[os.environ["COMPOSE_MODE"]]
    if result != "success" or {p.stem for p in receipts.glob("*.json")} != lanes:
        raise ValueError("Missing successful Compose lane")
    for lane in lanes:
        record = JobResult(**json.loads((receipts / f"{lane}.json").read_text()))
        if record != JobResult(job=lane, conclusion="success", **ids):
            raise ValueError(f"Invalid Compose receipt for {lane}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--long-run", action="store_true")
    record = sub.add_parser("record")
    record.add_argument("job")
    record.add_argument("--output", type=Path, required=True)
    compose = sub.add_parser("verify-compose")
    compose.add_argument("--receipts", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "plan":
        plan_candidate(args.output, Path(os.environ["GITHUB_OUTPUT"]), args.long_run)
    elif args.mode == "verify-compose":
        verify_compose(args.receipts, identity())
    else:
        ids = identity()
        write_job_result(
            args.output / (args.job + ".json"), JobResult(job=args.job, conclusion="success", **ids)
        )


if __name__ == "__main__":
    main()
