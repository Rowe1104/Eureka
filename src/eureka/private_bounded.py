"""Advance the installed WP-04 goal to a durable waiting point."""

import argparse
import json
import os
import sys
from typing import cast
from uuid import UUID

from pydantic import ValidationError

from eureka.bounded_host import BoundedHost
from eureka.dare.domain.authority import Rejected
from eureka.private_bounded_setup import PROTOCOL
from eureka.private_runtime import Deployment


def installed(deployment: Deployment) -> bool:
    c = deployment.config
    host = BoundedHost(deployment.connections.pg, deployment.store)
    with host._transaction(c.ref("project"), c.ref("manager")) as db:
        return (
            db.execute(
                """SELECT FROM research_goal g JOIN research_pack p
            ON (p.project_id,p.id)=(g.project_id,g.pack_id)
            WHERE (g.project_id,g.id,p.protocol)=(%s,%s,%s)""",
                (c.ref("project"), c.ref("goal"), PROTOCOL),
            ).fetchone()
            is not None
        )


def advance(deployment: Deployment, project: UUID) -> dict[str, str]:
    c = deployment.config
    if project != c.ref("project"):
        raise Rejected("project_mismatch")
    deployment.check()
    host = BoundedHost(deployment.connections.pg, deployment.store)
    goal = c.ref("goal")
    ref = host.run(c.context("manager", "bounded/advance"), goal)
    return dict(
        project_id=str(project),
        goal_ref=str(goal),
        run_ref=str(host.run_id(goal)),
        context_version_ref=str(ref),
    )


def _practice_input() -> bytes:
    data = sys.stdin.buffer.read(4097)
    if len(data) > 4096:
        raise Rejected("practice_input_limit")
    return data


def _practice(deployment: Deployment, args: argparse.Namespace) -> None:
    from eureka.bounded_practice import PracticeHost
    from eureka.dare.practice_contracts import PracticeInput

    config = deployment.config
    if os.environ.get("EUREKA_PRIVATE_PREVIEW") == "1" or args.project != config.ref("project"):
        raise Rejected("development_practice_required")
    deployment.check()
    host = PracticeHost(deployment.connections.pg, deployment.store)
    goal = config.ref("goal")
    manager = config.context("manager", f"bounded/practice/{args.practice}")
    match args.practice:
        case "allocate":
            try:
                spec = PracticeInput.model_validate_json(_practice_input())
            except ValidationError:
                raise Rejected("invalid_practice_input") from None
            ref = host.allocate(manager, goal, spec)
            print(json.dumps({"slot": str(spec.slot), "allocation_version": str(ref)}))
        case "measure":
            ref = host.measure(manager, goal, args.slot, args.allocation_version)
            print(json.dumps({"slot": str(args.slot), "result_version": str(ref)}))
        case "blind":
            reviewer = config.context("staff", "bounded/practice/blind")
            print(host.blind(reviewer, goal, args.slot).model_dump_json())
        case "exposure":
            print(json.dumps(host.exposure(manager, goal)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--orca", choices=("open", "reserve", "check", "finish", "block"))
    operation.add_argument("--practice", choices=("allocate", "measure", "blind", "exposure"))
    parser.add_argument("--slot", type=UUID)
    parser.add_argument("--allocation-version", type=UUID)
    args = parser.parse_args()
    if (args.slot is not None) != (args.practice in ("measure", "blind")) or (
        args.allocation_version is not None
    ) != (args.practice == "measure"):
        parser.error("measure requires --slot and --allocation-version; blind requires --slot")
    deployment = Deployment.load()
    if args.practice:
        try:
            _practice(deployment, args)
        except Rejected as exc:
            raise SystemExit(str(exc)) from None
    elif args.orca:
        from eureka.orca_study import BridgeEvidence, Operation, OrcaStudyHost

        if (
            os.environ.get("EUREKA_C1_DOMAIN") != "development"
            or os.environ.get("EUREKA_PRIVATE_PREVIEW") == "1"
            or args.project != deployment.config.ref("project")
        ):
            raise Rejected("development_c1_required")
        deployment.check()
        evidence = None
        if args.orca in ("reserve", "finish"):
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                raise Rejected("orca_receipt_limit")
            evidence = BridgeEvidence.model_validate_json(raw)
        host = OrcaStudyHost(deployment.connections.pg, deployment.store)
        view = host.command(
            deployment.config.context("manager", "bounded/orca"),
            deployment.config.ref("goal"),
            cast(Operation, args.orca),
            evidence,
        )
        print(view.model_dump_json())
    else:
        print(json.dumps(advance(deployment, args.project)))


if __name__ == "__main__":
    main()
