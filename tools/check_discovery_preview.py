"""Reconcile the fixed public discovery run with authorized, paginated research reads."""

import argparse
import json
import sys
from collections.abc import Callable
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from check_foundation_preview import compare, pages, rows_by
from private_preview import DOCKER, get_pr, identity, run, stack, verify_gate

Row = dict[str, Any]
CASES = {
    "proposal": ("candidate", None, 0),
    "repeat-search": ("rejected", "existing_research", 0),
    "method-gap": ("waiting", "missing_method", 0),
    "unknown-cost": ("waiting", "resource_authorization", None),
}


def linked(record: Row, role: str, ref: str) -> bool:
    return {"role": role, "version_ref": ref} in record["links"]


def check_discoveries(export: Row, receipt: Row) -> None:
    (goal,) = export["goals"]
    contexts = receipt["contexts"]
    versions = rows_by(goal["records"], "version_ref")
    if (
        receipt["project_id"] != export["project_id"]
        or receipt["goal_ref"] != goal["item"]["goal_ref"]
    ):
        raise ValueError("Command receipt belongs to a different project or goal")
    inventories = {ref for ref, row in versions.items() if row["kind"] == "context_manifest"}
    if len(set(contexts.values())) != len(contexts) or inventories != set(contexts.values()):
        raise ValueError("Command receipts and persisted context versions differ")
    for name, (status, category, cost) in CASES.items():
        context = versions[contexts[name]]
        discovery = context["payload"]["discovery"]
        if (discovery["status"], discovery["mode"]) != (status, "offline_synthetic"):
            raise ValueError(f"{name}: unexpected discovery status or mode")
        actual = discovery["actual_cost"]
        if actual != cost or type(actual) is not type(cost):
            raise ValueError(f"{name}: actual cost differs from the frozen case")
        barrier = discovery["barrier"]
        if category is None:
            if barrier is not None:
                raise ValueError("Candidate has an unexpected barrier")
        elif (
            not barrier
            or barrier["category"] != category
            or not all(barrier[k].strip() for k in ("reason", "restart_condition"))
        ):
            raise ValueError(f"{name}: barrier or restart condition missing")
        hypotheses = [
            r
            for r in versions.values()
            if r["kind"] == "mechanism_hypothesis"
            and linked(r, "context_manifest", context["version_ref"])
        ]
        if bool(hypotheses) != (status != "waiting"):
            raise ValueError(f"{name}: unexpected number of hypothesis versions")
        for hyp in hypotheses:
            data = hyp["payload"]
            if not data["alternatives"] or not data["falsifier"].strip():
                raise ValueError("Missing competitor or falsification condition")
            forecast = data["forecast"]
            rivals = forecast["alternative_predictions"]
            if (
                not forecast["falsifiers"]
                or not rivals
                or len(rivals) != len(data["alternatives"])
                or any(
                    rival.keys() != forecast["predictions"].keys()
                    or rival == forecast["predictions"]
                    for rival in rivals
                )
            ):
                raise ValueError("No distinguishing forecast on the supplied query")
            reviews = [
                r["payload"]
                for r in versions.values()
                if r["kind"] == "hypothesis_review"
                and linked(r, "mechanism_hypothesis", hyp["version_ref"])
            ]
            if len({r["reviewer"] for r in reviews}) < 2 or any(
                r["reviewer"] == r["generator"] for r in reviews
            ):
                raise ValueError("Missing independent or structural review of exact version")
        if hypotheses:
            last = max(hypotheses, key=lambda r: r["revision"])
            disposition = "retain" if status == "candidate" else "reject"
            if not any(
                r["kind"] == "hypothesis_review"
                and linked(r, "mechanism_hypothesis", last["version_ref"])
                and r["payload"]["reviewer"] == "independent-contrast-audit@1"
                and r["payload"]["disposition"] == disposition
                for r in versions.values()
            ):
                raise ValueError(f"{name}: final independent disposition differs")


def reconcile(read: Callable[[Row], Row], export: Row) -> Row:
    project = export["project_id"]
    (goal,) = export["goals"]
    item = goal["item"]
    compare([item], [i for p in pages(read, project) for i in p["items"]], "goal_ref")
    detail = list(pages(read, project, ref=item["goal_ref"]))
    if any(p["title"] != item["title"] for p in detail):
        raise ValueError("Goal title differs from persistence")
    compare(goal["records"], [r for p in detail for r in p["records"]], "version_ref")
    compare(goal["receipts"], [r for p in detail for r in p["receipts"]], "receipt_ref")
    return {
        "project_id": project,
        "goal": item["goal_ref"],
        "detail_pages": len(detail),
        "versions": len(goal["records"]),
        "receipts": len(goal["receipts"]),
    }


def operator_binding(pr: int, port: int, candidate: str, rollback_run: int | None = None) -> Row:
    root = Path.home() / ".local/state/eureka/preview" / str(pr)
    slot = root / json.loads((root / "state.json").read_bytes())["active"]
    facts = json.loads((slot / "public/build.json").read_bytes())
    if rollback_run is None:
        live = identity(get_pr(pr))
    else:
        owner = json.loads((slot / "owner.json").read_bytes())
        if owner["run_id"] != rollback_run:
            raise ValueError("Restored slot belongs to a different Gate run")
        live = {k: facts[k] for k in ("base_sha", "source_head_sha", "tested_candidate_sha")}
        verify_gate(pr, rollback_run, live)
    if (
        not live
        or live["tested_candidate_sha"] != candidate
        or any(facts[k] != v for k, v in live.items())
        or facts["work_package"] != "WP-02"
        or facts["freshness"] != ("current" if rollback_run is None else "stale")
        or facts["data_type"] != "synthetic"
        or stack(slot, "port", "web", "3000", capture=True) != f"127.0.0.1:{port}"
    ):
        raise ValueError("Operator facts differ from selected candidate or port")
    for service, field in (("web", "web_image"), ("private-workspace", "runtime_image")):
        container = stack(slot, "ps", "-q", service, capture=True)
        image = run(*DOCKER, "inspect", "--format", "{{.Image}}", container, capture=True)
        if image != facts[field]:
            raise ValueError("Running image differs from selected candidate")
        labels = json.loads(
            run(
                *DOCKER,
                "image",
                "inspect",
                "--format",
                "{{json .Config.Labels}}",
                image,
                capture=True,
            )
        )
        if any(labels.get("eureka." + k) != v for k, v in live.items()):
            raise ValueError("Running image labels differ from the verified candidate")
    return {
        **live,
        "slot": slot.name,
        "runtime_image": facts["runtime_image"],
        "web_image": facts["web_image"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument(
        "--rollback-run",
        type=int,
        help="Recheck the restored slot against its original successful Gate",
    )
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    code = sys.stdin.readline().strip()
    if not code or not 1024 <= args.port <= 65535:
        parser.error("Pipe a private browser code and supply the loopback port")
    export, receipt = (json.loads(p.read_bytes()) for p in (args.export, args.receipt))
    if export["tested_candidate_sha"] != receipt["tested_candidate_sha"]:
        raise ValueError("Operator export and command receipt refer to different candidates")
    check_discoveries(export, receipt)

    def read(query: Row) -> Row:
        conn = HTTPConnection("127.0.0.1", args.port, timeout=15)
        try:
            conn.request(
                "POST",
                "/workspace",
                json.dumps(query),
                {
                    "Authorization": "Bearer " + code,
                    "Origin": f"http://127.0.0.1:{args.port}",
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"Research view returned HTTP {response.status}")
            return json.loads(response.read())
        finally:
            conn.close()

    before = operator_binding(args.pr, args.port, export["tested_candidate_sha"], args.rollback_run)
    result = reconcile(read, export)
    if (
        operator_binding(args.pr, args.port, export["tested_candidate_sha"], args.rollback_run)
        != before
    ):
        raise ValueError("Operator deployment changed during research navigation")
    print(json.dumps({**result, "operator": before}, indent=2))


if __name__ == "__main__":
    main()
