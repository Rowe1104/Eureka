"""Run the offline engine through the normal private host and print exact context versions."""

import argparse
import json
import sys
from os import environ
from pathlib import Path
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest
from eureka.hypothesis_engine import Condition
from eureka.private_runtime import Deployment, PreviewBuild


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate", nargs="?", help="Verified synthetic WP-02 Preview candidate")
    parser.add_argument(
        "--run-id", type=UUID, help="Private synthetic host run; read a DiscoveryRequest from stdin"
    )
    args = parser.parse_args()
    host = Deployment.load()
    config = host.config
    if args.project != config.ref("project"):
        raise Rejected("project_mismatch")
    engine = DiscoveryHost(host.connections.pg, host.store)
    if args.run_id:
        if args.candidate or environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
            raise Rejected("private_development_only")
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise Rejected("discovery_request_limit")
        request = DiscoveryRequest.model_validate_json(raw)
        ref = engine.run(config.context("manager", "wp02/" + str(args.run_id)), request)
        print(json.dumps(dict(project_id=str(args.project), context_version_ref=str(ref))))
        return
    stamp = PreviewBuild.model_validate_json(Path("/run/eureka-preview/build.json").read_bytes())
    if (
        environ.get("EUREKA_PRIVATE_PREVIEW") != "1"
        or stamp.work_package != "WP-02"
        or stamp.tested_candidate_sha != args.candidate
        or stamp.freshness != "current"
    ):
        raise Rejected("synthetic_preview_required")
    spec = DiscoveryRequest(
        goal=config.ref("goal"),
        sources=(config.ref("study/source"),),
        conditions=(Condition(id="q1", features={"input": 3}),),
        method_ref=config.ref("study/method/observe"),
    )
    results = {}
    for label, request in (
        ("proposal", spec),
        ("repeat-search", spec),
        ("method-gap", spec.model_copy(update={"method_ref": None})),
        ("unknown-cost", spec.model_copy(update={"cost_state": "unknown"})),
    ):
        ctx = config.context("manager", "wp02/" + label)
        results[label] = str(engine.run(ctx, request))
    print(
        json.dumps(
            dict(
                project_id=str(args.project),
                tested_candidate_sha=args.candidate,
                goal_ref=str(spec.goal),
                contexts=results,
            )
        )
    )


if __name__ == "__main__":
    main()
