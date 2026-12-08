"""Windows operator bridge for the single e1529 submission through an isolated Orca terminal."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock, Timer
from typing import Any
from uuid import UUID

from orca_c1_client import (
    MODEL,
    account,
    check_profile,
    death_job,
    isolated_command,
    metadata,
    product_env,
)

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

    def __init__(self, root: Path, authority: str = AUTHORITY):
        self.authority = authority
        self.db = sqlite3.connect(root / "journal.sqlite3", timeout=5)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS trial(authority TEXT PRIMARY KEY, request TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS facts(sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL)"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS dispatched(authority TEXT PRIMARY KEY)")
        self.db.execute("CREATE TABLE IF NOT EXISTS launch_claim(authority TEXT PRIMARY KEY)")

    def reserve(self, request: str, binding: dict[str, Any]) -> None:
        with self.db:
            created = self.db.execute(
                "INSERT INTO trial VALUES (?,?) ON CONFLICT DO NOTHING", (self.authority, request)
            ).rowcount
            if created:
                self.db.execute(
                    "INSERT INTO facts(kind,data) VALUES ('preparation',?)", (json.dumps(binding),)
                )
            elif self.last("preparation") != binding:
                raise RuntimeError("machine_reservation_mismatch")

    def claim_launch(self, binding: dict[str, Any]) -> None:
        with self.db:
            self.db.execute("INSERT INTO launch_claim VALUES (?)", (self.authority,))
            self.db.execute(
                "INSERT INTO facts(kind,data) VALUES ('reservation',?)", (json.dumps(binding),)
            )

    def send_once(self, request: str) -> None:
        with self.db:
            if self.db.execute(
                "SELECT request FROM trial WHERE authority=?", (self.authority,)
            ).fetchone() != (request,):
                raise RuntimeError("machine_reservation_mismatch")
            self.db.execute("INSERT INTO dispatched VALUES (?)", (self.authority,))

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


def verify_coverage(
    path: Path, pinned: str, account_ref: str, authority: str = AUTHORITY
) -> dict[str, Any]:
    raw = path.read_bytes()
    if len(raw) > 4096 or digest(raw) != pinned:
        raise ValueError("coverage_digest_mismatch")
    fact = json.loads(raw)
    observed = datetime.fromisoformat(fact["observed_at"])
    if (
        fact.get("account_ref") != account_ref
        or fact.get("authority") != authority
        or fact.get("auto_reload") is not False
        or fact.get("credit_balance") != 0
        or fact.get("source") != "account_matched_native_billing_ui"
        or not timedelta(0) <= utc() - observed < timedelta(hours=1)
    ):
        raise ValueError("coverage_not_current")
    return fact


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
        guard_lock = Lock()
        closed = False

        def stop_tree() -> None:
            nonlocal closed
            with guard_lock:
                if not closed:
                    close()
                    closed = True

        remaining = (deadline - utc()).total_seconds()
        if remaining <= 0:
            stop_tree()
            raise TimeoutError
        watchdog = Timer(remaining, stop_tree)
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
            stop_tree()
            proc.wait(timeout=5)


def result(
    raw: bytes,
    workspace: Path,
    *,
    env: dict[str, str] | None = None,
    expected_model: str = MODEL,
    expected_effort: str | None = None,
    prompt_sha256: str | None = None,
) -> tuple[str, str, str, dict[str, Any], str]:
    rows = [json.loads(s) for s in raw.splitlines() if s.strip()]
    threads = [r["thread_id"] for r in rows if r["type"] == "thread.started"]
    usages = [r["usage"] for r in rows if r["type"] == "turn.completed"]
    if len(threads) != 1 or len(usages) != 1 or sum(r["type"] == "turn.started" for r in rows) != 1:
        raise ValueError("unexpected_turn_count")
    if expected_effort is None and prompt_sha256 is None and expected_model == MODEL:
        thread, turn, answer = completed_thread(workspace, threads[0], env=env)
    else:
        thread, turn, answer = completed_thread(
            workspace,
            threads[0],
            env=env,
            expected_model=expected_model,
            expected_effort=expected_effort,
            prompt_sha256=prompt_sha256,
        )
    return thread["id"], turn["id"], thread["model"], usages[0], answer


def completed_thread(
    workspace: Path,
    thread_id: str,
    *,
    env: dict[str, str] | None = None,
    expected_model: str = MODEL,
    expected_effort: str | None = None,
    prompt_sha256: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    summary, page = metadata(
        workspace,
        [
            ("thread/read", {"threadId": thread_id}),
            ("thread/turns/list", {"threadId": thread_id, "itemsView": "full", "limit": 2}),
        ],
        env=env,
    )
    thread = summary["thread"]
    if (
        thread["id"] != thread_id
        or page.get("nextCursor")
        or len(page["data"]) > 1
        or Path(thread["cwd"]).resolve() != workspace.resolve()
        or thread.get("model") != expected_model
    ):
        raise ValueError("provider_thread_mismatch")
    if not page["data"] or prompt_sha256 is not None:
        # 0.174 can return an empty paginated projection for a completed exec.
        # Its official exact-thread metadata also supplies the file of this research thread.
        path = Path(thread["path"])
        if (
            thread["source"] != "exec"
            or thread.get("sessionId") != thread_id
            or not path.name.endswith("-" + str(UUID(thread_id)) + ".jsonl")
            or path.stat().st_size > 4_000_000
        ):
            raise ValueError("research_transcript_not_bound")
        starts, contexts, ends = [], [], []
        user_inputs: list[str] = []
        token_usage = {}
        with path.open(encoding="utf-8") as f:
            header = json.loads(next(f))
            if (
                header["type"] != "session_meta"
                or header["payload"]["id"] != thread_id
                or Path(header["payload"]["cwd"]).resolve() != workspace.resolve()
            ):
                raise ValueError("research_transcript_not_bound")
            for line in f:
                row = json.loads(line)
                data = row["payload"]
                if row["type"] == "turn_context":
                    contexts.append((data.get("turn_id"), data.get("model")))
                    if expected_effort is not None and data.get("effort") != expected_effort:
                        raise ValueError("research_turn_effort_mismatch")
                elif row["type"] == "response_item" and data.get("role") == "user":
                    for block in data.get("content", []):
                        if block.get("type") != "input_text" or not isinstance(
                            block.get("text"), str
                        ):
                            raise ValueError("unexpected_research_input")
                        user_inputs.append(block["text"])
                elif row["type"] == "event_msg" and data.get("type") == "task_started":
                    starts.append(data["turn_id"])
                elif row["type"] == "event_msg" and data.get("type") == "task_complete":
                    ends.append((data["turn_id"], row["timestamp"], data.get("last_agent_message")))
                elif row["type"] == "event_msg" and data.get("type") == "token_count":
                    token_usage = (data.get("info") or {}).get("total_token_usage") or token_usage
        if (
            len(starts) != 1
            or len(ends) != 1
            or starts[0] != ends[0][0]
            or set(contexts) != {(starts[0], expected_model)}
        ):
            raise ValueError("unverified_research_turn")
        if prompt_sha256 is not None and (
            not user_inputs
            or digest(user_inputs[-1].encode()) != prompt_sha256
            or any(not line.startswith("<environment_context>") for line in user_inputs[:-1])
        ):
            raise ValueError("research_prompt_mismatch")
        turn_id, ended, answer = ends[0]
        if not isinstance(answer, str) or not 0 < len(answer.encode()) <= 16384:
            raise ValueError("missing_final_answer")
        return (
            thread,
            {
                "id": turn_id,
                "completedAt": datetime.fromisoformat(ended).timestamp(),
                "usage": token_usage,
            },
            answer,
        )
    turn = page["data"][0]
    messages = [
        i["text"]
        for i in turn["items"]
        if i["type"] == "agentMessage" and i.get("phase") in (None, "final_answer")
    ]
    if turn["status"] != "completed" or not messages or len(messages[-1].encode()) > 16384:
        raise ValueError("missing_final_answer")
    return thread, turn, messages[-1]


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
        completed_at = utc().isoformat()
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
            ended_at=completed_at,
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
    if not turn["ended_at"]:
        turn["ended_at"] = utc().isoformat()
    delivery = {**evidence, "receipt": turn, "answer": answer}
    journal.fact("delivery", delivery)
    persisted = host(container, project, "finish", delivery)
    journal.fact("persisted", persisted)


def reconcile(root: Path, journal: TrialJournal) -> dict[str, Any]:
    """Read only the original completed native thread; this path never invokes Codex exec."""
    original = journal.last("delivery") or journal.last("recovery")
    spec = journal.last("reservation")
    saved = journal.last("exec_receipt")
    if not spec or not saved or saved["exit_code"] != 0:
        raise RuntimeError("completed_exec_receipt_required")
    if original is None:
        receipt = spec["view"]["study"]["turn"].copy()
        intent = journal.last("launch_intent")
        if receipt["state"] != "reserved" or not intent:
            raise RuntimeError("local_dispatch_binding_required")
        receipt.update(state="send_unknown", orca_terminal_ref=intent["terminal"])
        original = {k: receipt[k] for k in ("account_ref", "coverage_ref", "request_sha256")}
        original.update(receipt=receipt, answer=None)
    old = original["receipt"]
    if old["state"] == "answered" and all(
        old["usage"][k] is not None for k in ("input_tokens", "output_tokens", "incremental_cost")
    ):
        return original
    if (
        old["state"] not in ("send_unknown", "answered")
        or len(saved["threads"]) != 1
        or len(saved["usage"]) != 1
        or saved["events"].count("turn.started") != 1
        or saved["events"].count("turn.completed") != 1
    ):
        raise RuntimeError("exact_turn_receipt_required")
    workspace = root / "workspace"
    thread, turn, answer = completed_thread(workspace, saved["threads"][0])
    quota = account(workspace, original["account_ref"])
    journal.fact("quota_after", quota)
    usage = {
        **(turn.get("usage") or {}),
        **{k: v for k, v in saved["usage"][0].items() if v is not None},
    }
    receipt = {
        **original["receipt"],
        "state": "answered",
        "confirmed_submissions": 1,
        "thread_ref": thread["id"],
        "turn_ref": turn["id"],
        "actual_model": thread["model"],
        "response_sha256": digest(answer.encode()),
        "stop_outcome": "not_needed",
        "ended_at": old["ended_at"]
        if old["state"] == "answered"
        else datetime.fromtimestamp(turn["completedAt"], UTC).isoformat(),
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "reasoning_output_tokens": usage.get("reasoning_output_tokens"),
            "backend_requests": None,
            "incremental_cost": 0,
        },
    }
    delivery = {**original, "receipt": receipt, "answer": answer}
    journal.fact("delivery", delivery)
    return delivery


def bind_reservation(
    journal: TrialJournal,
    container: str,
    project: str,
    view: dict[str, Any],
    evidence: dict[str, Any],
) -> dict[str, Any]:
    study = view["study"]
    request = study["turn"]["request_sha256"]
    binding = dict(
        project=project,
        container=container,
        run_ref=study["run_ref"],
        request_ref=study["turn"]["request_ref"],
        evidence=evidence,
    )
    if study["turn"]["state"] != "not_submitted" and journal.last("preparation") != binding:
        raise RuntimeError("unowned_host_reservation")
    # Commit the exact binding with the native slot before the first remote side effect.
    journal.reserve(request, binding)
    if study["turn"]["state"] == "not_submitted":
        view = host(container, project, "reserve", evidence)
    acquired = view["study"]
    turn = acquired["turn"]
    if (
        acquired["run_ref"] != binding["run_ref"]
        or turn["request_ref"] != binding["request_ref"]
        or turn["state"] != "reserved"
        or any(turn[k] != v for k, v in evidence.items())
    ):
        raise RuntimeError("host_reservation_mismatch")
    journal.claim_launch(dict(container=container, project=project, view=view))
    return view


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-reservation", action="store_true")
    parser.add_argument("--probe-terminal", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--container")
    parser.add_argument("--project")
    parser.add_argument("--account")
    parser.add_argument("--coverage-sha256")
    args = parser.parse_args()
    root = Path(os.environ["LOCALAPPDATA"]) / "Eureka" / "research" / AUTHORITY
    root.mkdir(parents=True, exist_ok=True)
    journal = TrialJournal(root)
    if args.reconcile:
        delivery = reconcile(root, journal)
        spec = journal.last("reservation")
        assert spec
        persisted = host(spec["container"], spec["project"], "finish", delivery)
        journal.fact("persisted", persisted)
        print(json.dumps(persisted))
        return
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
    staged = journal.last("preparation")
    if staged and not prior:
        if (staged["container"], staged["project"]) != (args.container, args.project):
            raise RuntimeError("bound_deployment_required")
        view = host(args.container, args.project, "open")
        if view["study"]["turn"]["state"] == "reserved" and utc() >= datetime.fromisoformat(
            view["study"]["permission"]["deadline"]
        ):
            # Even an expired coverage observation is sufficient to identify our own
            # already-committed slot for read-only recovery. This branch never launches.
            bind_reservation(journal, args.container, args.project, view, staged["evidence"])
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
    evidence = dict(
        request_sha256=request, account_ref=args.account, coverage_ref=args.coverage_sha256
    )
    view = bind_reservation(journal, args.container, args.project, view, evidence)
    if utc() >= datetime.fromisoformat(view["study"]["permission"]["deadline"]):
        raise RuntimeError("reservation_deadline_elapsed")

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
