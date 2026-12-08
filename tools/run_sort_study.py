"""Windows bridge for the single approved Item 132 run, inside its neutral Orca terminal."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from orca_c1_client import MODEL, account, check_profile, isolated_command, product_env
from run_orca_c1 import TrialJournal, digest, execute, result, single_process, utc, verify_coverage

STUDY = "3bd1c8f0-6cf8-4517-b459-5f7b081ca41f"
AUTHORITY = "WP04-132-" + STUDY
WORKSPACE = Path("D:/EurekaRun") / STUDY / "workspace"


def proposal_command(binary: str) -> list[str]:
    args = isolated_command(binary)
    args.extend(("-c", "suppress_unstable_features_warning=true"))
    for feature in (
        "code_mode_host",
        "multi_agent_v2",
        "computer_use",
        "view_image",
        "sleep_tool",
        "tool_suggest",
        "skill_mcp_dependency_install",
        "runtime_agent_instances",
        "enable_mcp_apps",
    ):
        args.extend(("--disable", feature))
    return args


def verify_text_turn(raw: bytes) -> None:
    started = False
    for line in raw.splitlines():
        event = json.loads(line)
        started = started or event.get("type") == "turn.started"
        item = event.get("item", {})
        if (
            not started
            and event.get("type") == "item.completed"
            and item.get("type") == "error"
            and item.get("message", "").startswith(
                "Code Mode is unavailable because code-mode host is disabled."
            )
        ):
            continue
        if event.get("type") not in (
            "thread.started",
            "turn.started",
            "item.started",
            "item.updated",
            "item.completed",
            "turn.completed",
        ) or (
            event["type"].startswith("item.")
            and event.get("item", {}).get("type") not in ("agent_message", "reasoning")
        ):
            raise ValueError("unexpected_research_client_activity")


class Transport:
    def __init__(self, root: Path, args: argparse.Namespace):
        self.root, self.args = root, args
        self.workspace = WORKSPACE
        if not re.fullmatch(r"[a-f0-9]{64}", args.container):
            raise ValueError("immutable local container ID required")
        self.project = str(UUID(args.project))
        self.binding = dict(
            container=args.container,
            project=self.project,
            approval=args.approval_sha256,
            coverage=args.coverage_sha256,
            account=args.account,
        )

    def verify_release(self) -> dict[str, Any]:
        raw = (self.root / "c2-approval.json").read_bytes()
        if (
            len(raw) > 8192
            or digest(raw) != self.args.approval_sha256
            or (self.root / "withdrawn").exists()
        ):
            raise RuntimeError("sort_release_unavailable")
        release = json.loads(raw)
        if (
            release["project"] != self.project
            or release["study"] != STUDY
            or release["account_ref"] != self.args.account
            or release["model"] != MODEL
            or release["decision"] != "owner_c2_released"
        ):
            raise RuntimeError("sort_release_mismatch")
        return release

    def client(self, release: dict[str, Any]) -> str:
        binary = shutil.which("codex.exe")
        if not binary:
            raise RuntimeError("codex_unavailable")
        with open(binary, "rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != release["client_sha256"]:
                raise RuntimeError("codex_artifact_changed")
        return binary

    def host(
        self, op: str, version: str | None = None, evidence: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.verify_release()
        view = execute(
            [
                "wsl.exe",
                "-d",
                "Ubuntu-24.04",
                "-u",
                "root",
                "--",
                "docker",
                "exec",
                "-i",
                self.args.container,
                "python",
                "-m",
                "eureka.private_sort_study",
                self.project,
                op,
            ],
            json.dumps(dict(expected_version=version, evidence=evidence)).encode(),
        )
        if (
            view["study"]["permission"]["approval_sha256"] != self.args.approval_sha256
            or view["study"]["run_ref"] != STUDY
            or digest(view["prompt"].encode()) != view["study"]["turn"]["request_sha256"]
        ):
            raise RuntimeError("sort_context_mismatch")
        return view

    def coverage(self) -> dict[str, object]:
        verify_coverage(
            self.root / "coverage.json", self.args.coverage_sha256, self.args.account, AUTHORITY
        )
        orca = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca")
        if not orca:
            raise RuntimeError("orca_unavailable")
        enrollment = execute([orca, "account", "list", "--agent", "codex", "--json"])["result"]
        if not any(
            a["id"] == enrollment["activeAccountId"]
            and a.get("providerAccountId") == self.args.account
            for a in enrollment["accounts"]
        ):
            raise RuntimeError("orca_account_changed")
        return account(self.workspace, self.args.account)

    def receipt(
        self, view: dict[str, Any], raw: bytes, when: str, journal: TrialJournal
    ) -> dict[str, Any]:
        verify_text_turn(raw)
        thread, turn_id, model, usage, answer = result(raw, self.workspace)
        measured_cost = None
        try:
            journal.fact("quota_after", self.coverage())
            measured_cost = 0
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            journal.fact("quota_after", {"status": "unknown"})
        receipt = {
            **view["study"]["turn"],
            "state": "answered",
            "confirmed_submissions": 1,
            "thread_ref": thread,
            "turn_ref": turn_id,
            "actual_model": model,
            "ended_at": when,
            "orca_terminal_ref": journal.last("launch_intent")["terminal"],
            "stop_outcome": "not_needed",
            "response_sha256": digest(answer.encode()),
            "usage": {
                **{
                    k: usage.get(k)
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cached_input_tokens",
                        "reasoning_output_tokens",
                    )
                },
                "backend_requests": None,
                "incremental_cost": measured_cost,
            },
        }
        return {**self.proof(view), "receipt": receipt, "answer": answer}

    def proof(self, view: dict[str, Any]) -> dict[str, Any]:
        return {
            "request_sha256": view["study"]["turn"]["request_sha256"],
            "account_ref": self.args.account,
            "coverage_ref": self.args.coverage_sha256,
        }

    def deliver(self, view: dict[str, Any], journal: TrialJournal) -> dict[str, Any]:
        spec = journal.last("reservation")
        if (
            spec is None
            or spec["view"]["study"]["turn"]["request_ref"] != view["study"]["turn"]["request_ref"]
        ):
            raise RuntimeError("original_reservation_required")
        saved = journal.last("native_exit")
        delivery = journal.last("delivery")
        if (
            saved
            and saved["code"] == 0
            and (
                not delivery
                or delivery["receipt"]["state"] == "send_unknown"
                or (
                    delivery["receipt"]["state"] == "answered"
                    and delivery["receipt"]["usage"]["incremental_cost"] is None
                )
            )
        ):
            # Only inspect the thread ID recorded by this exact submitted command. No invocation of exec here.
            try:
                delivery = self.receipt(
                    spec["view"], saved["stdout"].encode(), saved["ended_at"], journal
                )
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
                journal.fact("receipt_unresolved", {"kind": type(exc).__name__})
        if delivery is None:
            intent = journal.last("launch_intent")
            delivery = {
                **self.proof(view),
                "answer": None,
                "receipt": {
                    **spec["view"]["study"]["turn"],
                    "state": "send_unknown",
                    "ended_at": utc().isoformat(),
                    "confirmed_submissions": None,
                    "orca_terminal_ref": intent["terminal"] if intent else None,
                    "stop_outcome": "unknown",
                },
            }
        journal.fact("delivery", delivery)
        return self.host("finish", view["version_ref"], delivery)

    def submit(self, view: dict[str, Any], journal: TrialJournal) -> None:
        # The durable unique native send claim precedes the process. A restart with that
        # claim may only deliver/reconcile the original outcome.
        journal.send_once(view["study"]["turn"]["request_sha256"])
        deadline = datetime.fromisoformat(view["study"]["permission"]["deadline"])
        proof = self.proof(view)
        try:
            if any(self.workspace.iterdir()):
                raise RuntimeError("research_workspace_not_empty")
            check_profile(Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
            for parent in (self.workspace, *self.workspace.parents):
                check_profile(parent)
            journal.fact("quota_before", self.coverage())
            self.host("check", view["version_ref"])
            binary = self.client(self.verify_release())
            schema = self.workspace.parent / f"response-{view['study']['round_number']}.json"
            schema.write_text(json.dumps(view["response_schema"]), encoding="utf-8")
            journal.fact(
                "launch_intent",
                dict(terminal=os.environ["ORCA_TERMINAL_HANDLE"], at=utc().isoformat()),
            )
            code, raw = single_process(
                [*proposal_command(binary), "--output-schema", str(schema), "-"],
                view["prompt"].encode(),
                self.workspace,
                deadline,
                lambda: self.host("check", view["version_ref"]),
                product_env(),
            )
            journal.fact(
                "native_exit", dict(code=code, stdout=raw.decode(), ended_at=utc().isoformat())
            )
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            intent = journal.last("launch_intent")
            receipt = {
                **view["study"]["turn"],
                "state": "send_unknown" if intent else "stopped",
                "ended_at": utc().isoformat(),
                "confirmed_submissions": None if intent else 0,
                "orca_terminal_ref": intent["terminal"] if intent else None,
                "stop_outcome": "unknown" if intent else "not_needed",
            }
            journal.fact("fault", dict(error=type(exc).__name__))
            journal.fact("delivery", {**proof, "answer": None, "receipt": receipt})

    def run(self) -> dict[str, Any]:
        if not os.environ.get("ORCA_TERMINAL_HANDLE") or Path.cwd().resolve() != self.workspace:
            raise RuntimeError("neutral_orca_terminal_required")
        release = self.verify_release()
        self.client(release)
        image = (
            subprocess.check_output(
                [
                    "wsl.exe",
                    "-d",
                    "Ubuntu-24.04",
                    "-u",
                    "root",
                    "--",
                    "docker",
                    "inspect",
                    "--format",
                    "{{.Image}}",
                    self.args.container,
                ],
                timeout=10,
            )
            .decode()
            .strip()
        )
        if image != release["runtime_image"]:
            raise RuntimeError("sort_image_mismatch")
        repo = Path(__file__).resolve().parents[1]
        if (
            subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]).decode().strip()
            != release["candidate"]
        ):
            raise RuntimeError("sort_candidate_mismatch")
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "diff",
                "--quiet",
                "HEAD",
                "--",
                "tools/run_sort_study.py",
                "tools/run_orca_c1.py",
                "tools/orca_c1_client.py",
            ],
            check=True,
        )
        return self._drive()

    def _drive(self) -> dict[str, Any]:
        """Drive only from committed host views, including after a controller restart."""
        machine = TrialJournal(self.root, AUTHORITY)
        with closing(machine.db):
            machine.reserve(self.args.approval_sha256, self.binding)
            if not machine.last("opened"):
                machine.fact("preflight", self.coverage())
            view = self.host("open")
            clock = {
                "opened_at": view["study"]["permission"]["opened_at"],
                "deadline": view["study"]["permission"]["deadline"],
            }
            if machine.last("opened") not in (None, clock):
                raise RuntimeError("sort_window_changed")
            machine.fact("opened", clock)
            for _ in range(16):
                study = view["study"]
                n = study["round_number"]
                if n not in (1, 2):
                    raise RuntimeError("sort_limit")
                slot = self.root / f"slot-{n}"
                slot.mkdir(exist_ok=True)
                journal = TrialJournal(slot, f"{AUTHORITY}/{n}")
                with closing(journal.db):
                    state = study["turn"]["state"]
                    event = study["detail"]["event"]
                    if event == "waiting":
                        if study["detail"][
                            "reason"
                        ] != "orca_outcome_unresolved" or not journal.last("native_exit"):
                            break
                        updated = self.deliver(view, journal)
                        if updated["version_ref"] == view["version_ref"]:
                            break
                        view = updated
                    elif state in ("not_submitted", "reserved"):
                        key = study["turn"]["request_sha256"]
                        binding = {
                            **self.binding,
                            "slot": n,
                            "request_ref": study["turn"]["request_ref"],
                            "prompt": view["prompt"],
                            "prior_result": study["prior_result"],
                            **clock,
                        }
                        if state == "reserved" and journal.last("preparation") != binding:
                            raise RuntimeError("unowned_sort_reservation")
                        journal.reserve(key, binding)
                        if state == "not_submitted":
                            try:
                                journal.fact("admission", self.coverage())
                            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                                view = self.host("block", view["version_ref"])
                                break
                            view = self.host("reserve", view["version_ref"], self.proof(view))
                        if not journal.last("reservation"):
                            journal.claim_launch({"view": view})
                        # A previous controller may have crashed after the send claim and before recording stdout.
                        sent = journal.db.execute(
                            "SELECT 1 FROM dispatched WHERE authority=?", (journal.authority,)
                        ).fetchone()
                        if not sent:
                            self.submit(view, journal)
                        view = self.deliver(view, journal)
                    else:
                        view = self.host("advance", view["version_ref"])
                    journal.fact("persisted", view)
            return {
                "version": view["version_ref"],
                "round": view["study"]["round_number"],
                "detail": view["study"]["detail"],
                "deadline": clock["deadline"],
            }


def main() -> None:
    import msvcrt

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("container", "project", "account", "approval-sha256", "coverage-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    root = Path(os.environ["LOCALAPPDATA"]) / "Eureka" / "research" / AUTHORITY
    # Only one controller may query, submit or reconcile this pair of slots at a time.
    with (root / "controller.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        print(json.dumps(Transport(root, args).run(), ensure_ascii=True))


if __name__ == "__main__":
    main()
