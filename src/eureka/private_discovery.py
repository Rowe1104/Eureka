"""Run the offline engine through the normal private host and print exact context versions."""

import argparse
import json
import sys
from os import environ
from pathlib import Path
from typing import Literal
from uuid import UUID

from eureka.agenda import AgendaRequest, Replay
from eureka.agenda_dispatch import AgendaDispatchHost, release_record
from eureka.agenda_host import AgendaHost
from eureka.dare.agenda_admission import AgendaRelease, NativeMeter
from eureka.dare.bounded_contracts import Frozen
from eureka.dare.domain.authority import Rejected
from eureka.discovery_host import DiscoveryHost, DiscoveryRequest
from eureka.hypothesis_engine import Condition
from eureka.private_runtime import Deployment, PreviewBuild


class AgendaCommand(Frozen):
    request: AgendaRequest
    replay: Replay | None = None


class NativeCommand(AgendaCommand):
    operation: Literal["reserve", "check", "finish"]
    reservation: UUID | None = None
    meter: NativeMeter | None = None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate", nargs="?", help="Verified synthetic WP-02 Preview candidate")
    parser.add_argument(
        "--run-id", type=UUID, help="Private synthetic host run; read a DiscoveryRequest from stdin"
    )
    parser.add_argument(
        "--agenda", action="store_true", help="Freeze a local mission or import a bound replay"
    )
    parser.add_argument(
        "--agenda-native",
        action="store_true",
        help="Use a separately admitted original-key native turn",
    )
    args = parser.parse_args()
    host = Deployment.load()
    config = host.config
    if args.project != config.ref("project"):
        raise Rejected("project_mismatch")
    if args.agenda_native:
        if (
            args.agenda
            or not args.run_id
            or args.candidate
            or environ.get("EUREKA_PRIVATE_PREVIEW") == "1"
            or environ.get("EUREKA_AGENDA_DOMAIN") != "development"
        ):
            raise Rejected("agenda_native_not_authorized")

        def approved() -> tuple[str, AgendaRelease]:
            pin = environ.get("EUREKA_AGENDA_OWNER_PIN", "")
            path = Path("/run/eureka-agenda-release")
            if not pin or (path / "withdrawn").exists() or not (path / "approval.json").is_file():
                raise Rejected("agenda_native_not_authorized")
            with (path / "approval.json").open("rb") as f:
                return pin, release_record(
                    f.read(8193), pin, environ.get("EUREKA_AGENDA_CANDIDATE", "")
                )

        pin, release = approved()
        host.check()
        raw = sys.stdin.buffer.read(262145)
        if len(raw) > 262144:
            raise Rejected("discovery_request_limit")
        cmd = NativeCommand.model_validate_json(raw)
        view = AgendaDispatchHost(host.connections.pg, host.store).native(
            config.context("manager", "agenda/" + str(args.run_id)),
            cmd.request,
            cmd.operation,
            approved,
            reservation=cmd.reservation,
            meter=cmd.meter,
            replay=cmd.replay,
        )
        print(
            json.dumps(
                dict(
                    reservation=str(view.reservation),
                    submission=view.submission.model_dump(mode="json"),
                    prompt=view.prompt,
                    release=release.model_dump(mode="json"),
                    release_sha256=pin,
                )
            )
        )
        return
    if args.agenda:
        if not args.run_id or args.candidate or environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
            raise Rejected("private_development_only")
        raw = sys.stdin.buffer.read(262145)
        if len(raw) > 262144:
            raise Rejected("discovery_request_limit")
        command = AgendaCommand.model_validate_json(raw)
        host.check()
        agenda = AgendaHost(host.connections.pg, host.store)
        ctx = config.context("manager", "agenda/" + str(args.run_id))
        if command.replay is None:
            ref, visible = agenda.freeze(ctx, command.request)
            print(
                json.dumps(
                    dict(
                        context_version_ref=str(ref), mode="offline_replay", prompt=visible.prompt()
                    )
                )
            )
        else:
            ref = agenda.replay(ctx, command.request, command.replay)
            print(json.dumps(dict(selection_version_ref=str(ref), mode="offline_replay")))
        return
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
