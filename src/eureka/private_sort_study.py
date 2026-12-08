"""Bounded Development host. The deployment pins the Owner's receipt independently of stdin."""

import argparse
import os
import sys
from pathlib import Path
from typing import cast
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.dare.sort_approval import SortApproval
from eureka.dare.subscription_window import SubscriptionApproval
from eureka.private_runtime import Deployment
from eureka.sort_study import Command, Operation, SortStudyHost


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument(
        "operation", choices=("open", "reserve", "check", "finish", "advance", "block")
    )
    parser.add_argument(
        "--subscription", action="store_true", help="Use the separately pinned time-window release"
    )
    args = parser.parse_args()
    if (
        os.environ.get("EUREKA_SORT_DOMAIN") != "development"
        or os.environ.get("EUREKA_PRIVATE_PREVIEW") == "1"
    ):
        raise Rejected("private_sort_development_required")
    deployment = Deployment.load()
    deployment.check()
    project, goal = (deployment.config.ref(k) for k in ("project", "goal"))
    if args.project != project:
        raise Rejected("project_mismatch")
    release_dir = Path("/run/eureka-sort-release")
    pin = os.environ["EUREKA_SORT_OWNER_PIN"]

    def release() -> SortApproval | SubscriptionApproval:
        if (release_dir / "withdrawn").exists():
            raise Rejected("sort_release_withdrawn")
        if args.subscription:
            return SubscriptionApproval.verify(
                (release_dir / "subscription.json").read_bytes(),
                pin,
                project,
                goal,
                os.environ["EUREKA_SORT_CANDIDATE"],
            )
        return SortApproval.verify(
            (release_dir / "c2-approval.json").read_bytes(),
            pin,
            project,
            goal,
            os.environ["EUREKA_SORT_CANDIDATE"],
        )

    approval = release()

    def check_release() -> None:
        release()

    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise Rejected("sort_command_limit")
    command = Command.model_validate_json(raw or b"{}")
    host = SortStudyHost(deployment.connections.pg, deployment.store)
    view = host.command(
        deployment.config.context("manager", "bounded/sort-study"),
        goal,
        approval,
        pin,
        cast(Operation, args.operation),
        command,
        check_release,
    )
    print(view.model_dump_json())


if __name__ == "__main__":
    main()
