"""Windows operator bridge for the single e1529 submission through an isolated Orca terminal."""

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Timer
from typing import Any
from uuid import UUID

from orca_c1_client import MODEL, account, check_profile, isolated_command, metadata, product_env

AUTHORITY = "C1-130-e1529"


def utc() -> datetime:
    return datetime.now(UTC)


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def execute(argv: list[str], data: bytes | None = None, timeout: float = 30) -> dict[str, Any]:
    proc = subprocess.run(
        argv, input=data or b"", capture_output=True, check=False, timeout=timeout
    )
    if proc.returncode:
        raise RuntimeError(f"command_failed_{Path(argv[0]).stem}_{proc.returncode}")
    return json.loads(proc.stdout)


def host(
    container: str, project: str, op: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    if len(container) != 64 or any(c not in "0123456789abcdef" for c in container):
        raise ValueError("immutable local container ID required")
    return execute(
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
            container,
            "python",
            "-m",
            "eureka.private_bounded",
            str(UUID(project)),
            "--orca",
            op,
        ],
        json.dumps(data).encode() if data else None,
        timeout=25,
    )


class TrialJournal:
    """This single machine/user trial survives container, database and directory restarts."""

    def __init__(self, root: Path):
        self.db = sqlite3.connect(root / "journal.sqlite3", timeout=5)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS trial(authority TEXT PRIMARY KEY, request TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS facts(sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL)"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS dispatched(authority TEXT PRIMARY KEY)")

    def reserve(self, request: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO trial VALUES (?,?)", (AUTHORITY, request))

    def send_once(self, request: str) -> None:
        with self.db:
            if self.db.execute(
                "SELECT request FROM trial WHERE authority=?", (AUTHORITY,)
            ).fetchone() != (request,):
                raise RuntimeError("machine_reservation_mismatch")
            self.db.execute("INSERT INTO dispatched VALUES (?)", (AUTHORITY,))

    def fact(self, kind: str, data: dict[str, Any]) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO facts(kind,data) VALUES (?,?)",
                (kind, json.dumps(data, ensure_ascii=False)),
            )

    def last(self, kind: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT data FROM facts WHERE kind=? ORDER BY sequence DESC LIMIT 1", (kind,)
        ).fetchone()
        return json.loads(row[0]) if row else None


def verify_coverage(path: Path, pinned: str, account_ref: str) -> dict[str, Any]:
    raw = path.read_bytes()
    if len(raw) > 4096 or digest(raw) != pinned:
        raise ValueError("coverage_digest_mismatch")
    fact = json.loads(raw)
    observed = datetime.fromisoformat(fact["observed_at"])
    if (
        fact.get("account_ref") != account_ref
        or fact.get("authority") != AUTHORITY
        or fact.get("auto_reload") is not False
        or fact.get("credit_balance") != 0
        or fact.get("source") != "account_matched_native_billing_ui"
        or not timedelta(0) <= utc() - observed < timedelta(hours=1)
    ):
        raise ValueError("coverage_not_current")
    return fact


def death_job(proc: subprocess.Popen[bytes]) -> Any:
    """Closing the controller (including abnormal exit) terminates the child process tree."""
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    # The extended information structure on 64-bit Windows starts with two
    # LARGE_INTEGER limits and the DWORD LimitFlags; its documented size is 144.
    if ctypes.sizeof(ctypes.c_void_p) != 8 or not job:
        raise RuntimeError("windows_job_unavailable")
    limits = ctypes.create_string_buffer(144)
    ctypes.c_uint32.from_buffer(limits, 16).value = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(
        job, 9, limits, len(limits)
    ) or not kernel.AssignProcessToJobObject(job, int(proc._handle)):
        kernel.CloseHandle(job)
        raise RuntimeError("windows_job_assignment_failed")
    return lambda: kernel.CloseHandle(job)


def single_process(
    argv: list[str],
    prompt: bytes,
    workspace: Path,
    deadline: datetime,
    check: Any,
    env: dict[str, str],
) -> tuple[int, bytes]:
    remaining = (deadline - utc()).total_seconds()
    if remaining <= 0:
        raise TimeoutError
    with subprocess.Popen(
        argv,
        cwd=workspace,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            close = death_job(proc)
        except BaseException:
            proc.kill()
            raise
        # This guard runs even when the host's independent authorization check is slow.
        watchdog = Timer(remaining, proc.kill)
        watchdog.start()
        try:
            while True:
                try:
                    stdout, _ = proc.communicate(
                        prompt, timeout=max(0.01, min(4, (deadline - utc()).total_seconds()))
                    )
                    if utc() >= deadline:
                        raise TimeoutError
                    return proc.returncode, stdout
                except subprocess.TimeoutExpired:
                    prompt = None
                    if utc() >= deadline:
                        raise TimeoutError from None
                    check()
        finally:
            watchdog.cancel()
            close()
            proc.wait(timeout=5)


def result(
    raw: bytes, workspace: Path, *, env: dict[str, str] | None = None
) -> tuple[str, str, str, dict[str, Any], str]:
    rows = [json.loads(s) for s in raw.splitlines() if s.strip()]
    threads = [r["thread_id"] for r in rows if r["type"] == "thread.started"]
    usages = [r["usage"] for r in rows if r["type"] == "turn.completed"]
    if len(threads) != 1 or len(usages) != 1 or sum(r["type"] == "turn.started" for r in rows) != 1:
        raise ValueError("unexpected_turn_count")
    thread = metadata(
        workspace, [("thread/read", {"threadId": threads[0], "includeTurns": True})], env=env
    )[0]["thread"]
    if (
        thread["id"] != threads[0]
        or len(thread["turns"]) != 1
        or Path(thread["cwd"]).resolve() != workspace.resolve()
        or thread.get("model") != MODEL
    ):
        raise ValueError("provider_thread_mismatch")
    turn = thread["turns"][0]
    messages = [
        i["text"]
        for i in turn["items"]
        if i["type"] == "agentMessage" and i.get("phase") in (None, "final_answer")
    ]
    if turn["status"] != "completed" or not messages or len(messages[-1].encode()) > 16384:
        raise ValueError("missing_final_answer")
    return thread["id"], turn["id"], thread["model"], usages[0], messages[-1]


def run_reserved(root: Path, journal: TrialJournal) -> None:
    spec = journal.last("reservation")
    if spec is None:
        raise RuntimeError("reservation_missing")
    workspace = root / "workspace"
    if Path.cwd().resolve() != workspace.resolve() or not os.environ.get("ORCA_TERMINAL_HANDLE"):
        raise RuntimeError("isolated_orca_terminal_required")
    container, project = spec["container"], spec["project"]
    view = spec["view"]
    turn = view["study"]["turn"].copy()
    evidence = {k: turn[k] for k in ("request_sha256", "account_ref", "coverage_ref")}
    deadline = datetime.fromisoformat(view["study"]["permission"]["deadline"])

    def check() -> None:
        host(container, project, "check")

    journal.send_once(turn["request_sha256"])
    answer = None
    try:
        if any(workspace.iterdir()):
            raise RuntimeError("research_workspace_not_empty")
        check_profile(Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
        verify_coverage(root / "coverage.json", turn["coverage_ref"], turn["account_ref"])
        journal.fact("quota_before", account(workspace, turn["account_ref"]))
        check()
        binary = shutil.which("codex.exe")
        if not binary:
            raise RuntimeError("codex_unavailable")
        prompt = view["prompt"].encode()
        if digest(prompt) != turn["request_sha256"]:
            raise RuntimeError("prompt_digest_mismatch")
        turn["orca_terminal_ref"] = os.environ["ORCA_TERMINAL_HANDLE"]
        journal.fact(
            "launch_intent", {"terminal": turn["orca_terminal_ref"], "at": utc().isoformat()}
        )
        schema = root / "response-schema.json"
        schema.write_text(json.dumps(view["response_schema"]), encoding="utf-8")
        code, raw = single_process(
            [*isolated_command(binary), "--output-schema", str(schema), "-"],
            prompt,
            workspace,
            deadline,
            check,
            product_env(),
        )
        rows = [json.loads(s) for s in raw.splitlines() if s.strip()]
        journal.fact(
            "exec_receipt",
            {
                "exit_code": code,
                "events": [r.get("type") for r in rows],
                "threads": [r.get("thread_id") for r in rows if r.get("type") == "thread.started"],
                "usage": [r.get("usage") for r in rows if r.get("type") == "turn.completed"],
            },
        )
        if code:
            raise RuntimeError("codex_turn_failed")
        # Read only this dedicated, just-created thread through the product metadata API.
        thread, turn_id, model, usage, answer = result(raw, workspace)
        cost = None
        try:
            journal.fact("quota_after", account(workspace, turn["account_ref"]))
            cost = 0
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            journal.fact("quota_after", {"status": "unknown"})
        turn.update(
            state="answered",
            confirmed_submissions=1,
            thread_ref=thread,
            turn_ref=turn_id,
            actual_model=model,
            response_sha256=digest(answer.encode()),
            stop_outcome="not_needed",
            usage={
                "input_tokens": usage.get("input_tokens"),
                "cached_input_tokens": usage.get("cached_input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "reasoning_output_tokens": usage.get("reasoning_output_tokens"),
                "backend_requests": None,
                "incremental_cost": cost,
            },
        )
    except Exception as exc:
        intent = journal.last("launch_intent")
        turn.update(
            state="timed_out"
            if isinstance(exc, TimeoutError)
            else ("send_unknown" if intent else "stopped"),
            confirmed_submissions=None if intent else 0,
            stop_outcome="confirmed"
            if isinstance(exc, TimeoutError)
            else ("unknown" if intent else "not_needed"),
        )
        journal.fact(
            "fault",
            {
                "kind": type(exc).__name__,
                "reason": str(exc)[:160] if isinstance(exc, RuntimeError) else "unresolved",
            },
        )
    turn["ended_at"] = utc().isoformat()
    delivery = {**evidence, "receipt": turn, "answer": answer}
    journal.fact("delivery", delivery)
    persisted = host(container, project, "finish", delivery)
    journal.fact("persisted", persisted)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-reservation", action="store_true")
    parser.add_argument("--probe-terminal", action="store_true")
    parser.add_argument("--container")
    parser.add_argument("--project")
    parser.add_argument("--account")
    parser.add_argument("--coverage-sha256")
    args = parser.parse_args()
    root = Path(os.environ["LOCALAPPDATA"]) / "Eureka" / "research" / AUTHORITY
    root.mkdir(parents=True, exist_ok=True)
    journal = TrialJournal(root)
    if args.probe_terminal:
        workspace = root / "workspace"
        fact = {
            "cwd_matches": Path.cwd().resolve() == workspace.resolve(),
            "empty": not any(workspace.iterdir()),
            "terminal_handle": os.environ.get("ORCA_TERMINAL_HANDLE"),
        }
        try:
            check_profile(Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
            fact["account"] = account(workspace, args.account)
        finally:
            journal.fact("terminal_probe", fact)
        return
    if args.execute_reservation:
        run_reserved(root, journal)
        return
    if not all((args.container, args.project, args.account, args.coverage_sha256)):
        parser.error("container, project, account and coverage digest required")
    delivery = journal.last("delivery")
    if delivery:
        spec = journal.last("reservation")
        if not spec or (spec["container"], spec["project"]) != (args.container, args.project):
            raise RuntimeError("bound_deployment_required")
        print(json.dumps(host(args.container, args.project, "finish", delivery)))
        return
    prior = journal.last("reservation")
    if prior:
        if (prior["container"], prior["project"]) != (args.container, args.project):
            raise RuntimeError("bound_deployment_required")
        view = prior["view"]
        deadline = datetime.fromisoformat(view["study"]["permission"]["deadline"])
        if utc() < deadline:
            print(
                json.dumps(
                    {"status": "reserved", "deadline": deadline.isoformat(), "resend": False}
                )
            )
            return
        pending = journal.last("recovery")
        if pending is None:
            turn = view["study"]["turn"].copy()
            turn.update(
                state="send_unknown",
                confirmed_submissions=None,
                ended_at=utc().isoformat(),
                stop_outcome="unknown",
            )
            pending = {k: turn[k] for k in ("request_sha256", "account_ref", "coverage_ref")}
            pending.update(receipt=turn, answer=None)
            journal.fact("recovery", pending)
        print(json.dumps(host(args.container, args.project, "finish", pending)))
        return
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    view = host(args.container, args.project, "open")
    try:
        verify_coverage(root / "coverage.json", args.coverage_sha256, args.account)
        journal.fact("admission", account(workspace, args.account))
    except Exception:
        host(args.container, args.project, "block")
        raise
    orca = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca")
    if not orca:
        raise RuntimeError("orca_unavailable")
    enrollment = execute([orca, "account", "list", "--agent", "codex", "--json"])["result"]
    if not any(
        a["id"] == enrollment["activeAccountId"] and a.get("providerAccountId") == args.account
        for a in enrollment["accounts"]
    ):
        raise RuntimeError("orca_account_changed")
    request = view["study"]["turn"]["request_sha256"]
    if digest(view["prompt"].encode()) != request:
        raise RuntimeError("prompt_digest_mismatch")
    execute([orca, "repo", "add", "--kind", "folder", "--path", str(workspace), "--json"])
    if any(workspace.iterdir()):
        raise RuntimeError("workspace_not_empty")
    journal.reserve(request)
    evidence = dict(
        request_sha256=request, account_ref=args.account, coverage_ref=args.coverage_sha256
    )
    view = host(args.container, args.project, "reserve", evidence)
    journal.fact("reservation", dict(container=args.container, project=args.project, view=view))

    def ps(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    cmd = f"& {ps(sys.executable)} {ps(str(Path(__file__).resolve()))} --execute-reservation"
    # Lost launch acknowledgement is never retried. The independent native child owns the deadline.
    launch = execute(
        [
            orca,
            "terminal",
            "create",
            "--worktree",
            "path:" + str(workspace),
            "--title",
            "Eureka C1 e1529",
            "--shell",
            "powershell.exe",
            "--command",
            cmd,
            "--json",
        ]
    )
    journal.fact("orca_terminal", launch["result"])
    print(
        json.dumps(
            {
                "reserved": request,
                "journal": str(root / "journal.sqlite3"),
                "deadline": view["study"]["permission"]["deadline"],
            }
        )
    )


if __name__ == "__main__":
    main()
