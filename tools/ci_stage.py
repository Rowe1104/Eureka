"""Plan a candidate once and collect explicit CI receipts from its executing jobs."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from change_impact import (
    DESIGN_INPUTS,
    classify_changes,
    git_changed_files,
    git_rev_parse,
    is_static_doc,
)
from ci_groups import L1_JOB_BY_GROUP, L3_JOB, L4_JOB
from compose_coverage import covered_cases
from compose_impact import select_science
from compose_lanes import FULL_LANES, WRITE_LANES, collection_digest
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
    comparison = os.environ.get("COMPARISON_CHANGE", "")
    diff_base, diff_head = ids["base_sha"], ids["tested_candidate_sha"]
    if comparison:
        if not (
            manual
            and os.environ["GITHUB_REF"].startswith("refs/heads/Rowe1104/wp00-benchmark-")
            and re.fullmatch(r"[0-9a-f]{40}", comparison)
            and not long_run
        ):
            raise ValueError(
                "Historical impact replay requires a frozen benchmark branch and a full commit SHA"
            )
        subprocess.run(["git", "merge-base", "--is-ancestor", comparison, diff_head], check=True)
        diff_head, diff_base = comparison, git_rev_parse(comparison + "^1")
    try:
        files = git_changed_files(diff_base, diff_head)
    except (RuntimeError, UnicodeError):
        error = "diff_unavailable"
    release = (manual and not comparison) or os.environ.get("RELEASE_CANDIDATE") == "true"
    plan = classify_changes(
        files, **ids, diff_error="full_candidate_validation" if release else error
    )
    data = plan.to_dict()
    data["impact_diff"] = {
        "base": diff_base,
        "head": diff_head,
        "historical_replay": bool(comparison),
    }
    data["compose"] = select_science(data, release=release)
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
    lanes: list[str] = []
    if "l2-system-acceptance" in required:
        if data["compose"]["web_smoke_only"]:
            lanes = ["web-smoke"]
        elif os.environ.get("COMPOSE_MODE") == "serial":
            lanes = ["all"]
        elif data["compose"]["full_reason"]:
            lanes = list(FULL_LANES)
        else:
            lanes = ["phases"]
            if any(row["selected"] for row in data["compose"]["scenarios"].values()):
                lanes.append("science")
    with github_output.open("a") as handle:
        na_checks = [
            name
            for name, job in (("S0 Python", "l0-python"), ("S0 Web", "l0-web"))
            if job not in required
        ]
        print("na_checks=" + json.dumps(na_checks), file=handle)
        for job in ("python", "web"):
            print(f"run_{job}=" + str(f"l0-{job}" in required).lower(), file=handle)
        static_only = plan.matched_rules == ("static-docs",)
        doc_image = plan.fail_closed or any(
            is_static_doc(p) or p in DESIGN_INPUTS or p in {"Dockerfile", ".dockerignore"}
            for p in files
        )
        print("doc_image=" + str(doc_image).lower(), file=handle)
        print("static_only=" + str(static_only).lower(), file=handle)
        print("compose_lanes=" + json.dumps(lanes), file=handle)
        print("distributed_write=" + str(lanes == list(FULL_LANES)).lower(), file=handle)
        print("components=" + json.dumps(components), file=handle)
        print("run_components=" + str(bool(components)).lower(), file=handle)
        print("run_l2=" + str("l2-system-acceptance" in required).lower(), file=handle)


def verify_write_partition(receipts: Path) -> None:
    observed: set[str] = set()
    expected = set()
    for lane in WRITE_LANES:
        row = json.loads((receipts / "write" / f"{lane}.json").read_text())
        outcomes = row["node_outcomes"]
        if (
            row["phase"] != "write"
            or row["write_lane"] != lane
            or row["credited"]
            or row["integrity_errors"]
            or row["collected"] != len(outcomes)
            or row["executed"] != len(outcomes)
            or observed.intersection(outcomes)
            or any(outcome != "passed" for outcome in outcomes.values())
        ):
            raise ValueError(f"Invalid strict write results for {lane}")
        expected.add(row["collection_sha256"])
        observed.update(outcomes)
    if not observed or expected != {collection_digest(observed)}:
        raise ValueError("Strict write results do not cover the full pytest collection")


def verify_compose(receipts: Path, ids: dict[str, str]) -> None:
    required = os.environ["RUN_L2"]
    result = os.environ["PARTS_RESULT"]
    if os.environ["PLAN_RESULT"] != "success" or required not in {"true", "false"}:
        raise ValueError("Missing successful L2 plan")
    # The image-path assertion moved out of the full stack into validate.
    # S0 Compose is required on main and must still propagate its failure.
    doc_image = os.environ["DOC_IMAGE"]
    if doc_image not in {"true", "false"} or (
        doc_image == "true" and os.environ["VALIDATE_RESULT"] != "success"
    ):
        raise ValueError("Missing successful verify image path check")
    if required == "false":
        if result != "skipped":
            raise ValueError("Unexpected Compose result for inapplicable L2")
        return
    expected_components = {"true": "success", "false": "skipped"}
    if os.environ["COMPONENTS_RESULT"] != expected_components[os.environ["RUN_COMPONENTS"]]:
        raise ValueError("Missing successful planned components for L2")
    lanes = set(json.loads(os.environ["COMPOSE_LANES"]))
    if lanes not in (set(FULL_LANES), {"science", "phases"}, {"phases"}, {"all"}, {"web-smoke"}):
        raise ValueError("Invalid Compose lane plan")
    if result != "success" or {p.stem for p in receipts.glob("*.json")} != lanes:
        raise ValueError("Missing successful Compose lane")
    for lane in lanes:
        record = JobResult(**json.loads((receipts / f"{lane}.json").read_text()))
        if record != JobResult(job=lane, conclusion="success", **ids):
            raise ValueError(f"Invalid Compose receipt for {lane}")
    if lanes == set(FULL_LANES):
        verify_write_partition(receipts)


def write_compose_inputs(
    data: dict[str, Any], diagnostics: Path, output: Path, ids: dict[str, str]
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        if any(data.get(k) != v for k, v in ids.items()):
            raise ValueError("L2 plan differs from this checkout")
        result = dict(
            **ids, **data["compose"], passed=True, covered=covered_cases(data, diagnostics)
        )
    except (KeyError, OSError, ParseError, TypeError, ValueError) as exc:
        output.write_text(
            json.dumps(
                dict(
                    **ids,
                    passed=False,
                    reason="component_coverage_unverified",
                    error_type=type(exc).__name__,
                ),
                indent=2,
            )
            + "\n"
        )
        raise
    output.write_text(json.dumps(result, indent=2) + "\n")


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
    inputs = sub.add_parser("compose-inputs")
    inputs.add_argument("--plan", type=Path, required=True)
    inputs.add_argument("--diagnostics", type=Path, required=True)
    inputs.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "plan":
        plan_candidate(args.output, Path(os.environ["GITHUB_OUTPUT"]), args.long_run)
    elif args.mode == "verify-compose":
        verify_compose(args.receipts, identity())
    elif args.mode == "compose-inputs":
        data = json.loads(args.plan.read_text())
        write_compose_inputs(data, args.diagnostics, args.output, identity())
    else:
        ids = identity()
        write_job_result(
            args.output / (args.job + ".json"), JobResult(job=args.job, conclusion="success", **ids)
        )


if __name__ == "__main__":
    main()
