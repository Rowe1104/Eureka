"""Drive one admitted agenda turn through the native Codex CLI and its credential-free loopback."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from probe_codex_request_bound import probe
from run_orca_c1 import TrialJournal, execute
from run_sort_study import proposal_command, verify_text_turn


def run_turn(view: dict[str, Any], fixture_answer: str, guard: Any) -> dict[str, Any]:
    release = view["release"]
    if (
        release["destination"] != "credential_free_loopback"
        or release["account"] != "no_credentials"
    ):
        raise RuntimeError("codex_hard_meter_unavailable")
    binary = shutil.which("codex.exe") or shutil.which("codex")
    if not binary:
        raise RuntimeError("codex_unavailable")
    with open(binary, "rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != release["client_sha256"]:
            raise RuntimeError("codex_client_changed")
    # The local substitute returns exactly 4 input and 1 output token as test metering.
    remaining = (datetime.fromisoformat(release["deadline"]) - datetime.now(UTC)).total_seconds()
    if release["max_tokens"] < 5 or remaining <= 0:
        raise RuntimeError("agenda_budget_exhausted")
    guard()
    fact = probe(
        binary,
        "success",
        proposal_command,
        verify_text_turn,
        prompt=view["prompt"],
        fixture_answer=fixture_answer,
        guard=guard,
        request_limit=min(release["max_requests"], release["max_tokens"] // 5),
        timeout=min(30, remaining),
        capture=True,
    )
    if (
        fact["advertised_tools"]
        or fact["exit_code"] != 0
        or fact["model"] != release["model"]
        or fact["inference_posts"] > release["max_requests"]
    ):
        raise RuntimeError("unsettled_native_turn")
    digest = hashlib.sha256(view["prompt"].encode()).hexdigest()
    data = dict(
        thread_ref=fact["thread"], turn_ref=fact["turn"], model=fact["model"], prompt_sha256=digest
    )
    replay = dict(
        format="codex_thread_read", content=json.dumps({**data, "answer": fact["answer"]})
    )
    meter = dict(
        **data,
        request_ref=release["request_ref"],
        release_sha256=view["release_sha256"],
        local_requests=fact["inference_posts"],
        input_tokens=fact["usage"]["input_tokens"],
        output_tokens=fact["usage"]["output_tokens"],
    )
    return dict(reservation=view["reservation"], meter=meter, replay=replay)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("container", help="Immutable private Development container ID")
    parser.add_argument("project", type=UUID)
    parser.add_argument("run_id", type=UUID)
    parser.add_argument(
        "request", type=Path, help="JSON object containing the frozen goal and source IDs"
    )
    parser.add_argument(
        "answer", type=Path, help="Bound synthetic response for the loopback fixture"
    )
    parser.add_argument(
        "journal", type=Path, help="Dedicated per-run directory for original-key recovery"
    )
    args = parser.parse_args()
    if not re.fullmatch("[a-f0-9]{64}", args.container):
        raise ValueError("immutable container required")
    request = json.loads(args.request.read_bytes())
    docker = ["wsl.exe", "-d", "Ubuntu-24.04", "-u", "root", "--", "docker"]
    command = [
        *docker,
        "exec",
        "-i",
        args.container,
        "python",
        "-m",
        "eureka.private_discovery",
        str(args.project),
        "--agenda-native",
        "--run-id",
        str(args.run_id),
    ]

    def host(op: str, **fields: Any) -> dict[str, Any]:
        return execute(command, json.dumps(dict(request=request, operation=op, **fields)).encode())

    view = host("reserve")
    release = view["release"]
    root = Path(__file__).resolve().parents[1]
    sha = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    image = subprocess.check_output(
        [*docker, "inspect", "--format", "{{.Image}}", args.container], text=True
    ).strip()
    if release["candidate"] != sha or image != release["runtime_image"]:
        raise RuntimeError("agenda_candidate_changed")
    subprocess.run(["git", "-C", str(root), "diff", "--quiet", "HEAD", "--", "tools"], check=True)
    args.journal.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = TrialJournal(args.journal, str(args.run_id))
    with closing(journal.db):
        pin = view["release_sha256"]
        journal.reserve(
            pin,
            dict(
                project=str(args.project),
                run_id=str(args.run_id),
                container=args.container,
                request=request,
                release=pin,
            ),
        )
        delivery = journal.last("delivery")
        if view["prompt"] is not None:
            journal.send_once(pin)
            if args.answer.stat().st_size > 65536:
                raise ValueError("oversized fixture")
            answer = args.answer.read_text(encoding="utf-8")
            delivery = run_turn(
                view, answer, lambda: host("check", reservation=view["reservation"])
            )
            journal.fact("delivery", delivery)
        if delivery:
            view = host("finish", **delivery)
        print(json.dumps(view["submission"]))


if __name__ == "__main__":
    main()
