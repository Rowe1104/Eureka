"""Advance the installed WP-04 goal to a durable waiting point."""

import argparse
import json
import os
import sys
from typing import cast
from uuid import UUID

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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("--orca", choices=("open", "reserve", "check", "finish", "block"))
    args = parser.parse_args()
    deployment = Deployment.load()
    if args.orca:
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
