"""Trusted native one-turn Codex client. Uses the logged-in product, with no credential export."""

import ctypes
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from threading import Timer
from typing import Any

MODEL = "gpt-6.2-astra"
DISABLED = (
    "shell_tool",
    "unified_exec",
    "multi_agent",
    "apps",
    "plugins",
    "image_generation",
    "memories",
    "hooks",
    "goals",
    "code_mode",
)


def product_env() -> dict[str, str]:
    # Inherit the normal product login location. Never open an auth file or forward API keys.
    names = {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "TMP",
        "TEMP",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "CODEX_HOME",
        "LANG",
    }
    return {name: os.environ[name] for name in names if name in os.environ}


def isolated_command(binary: str) -> list[str]:
    args = [
        binary,
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--json",
        "-m",
        MODEL,
        "--enable",
        "skip_host_skill_discovery",
    ]
    for feature in DISABLED:
        args.extend(("--disable", feature))
    for option in (
        "project_doc_max_bytes=0",
        'web_search="disabled"',
        'model_provider="openai"',
        'forced_login_method="chatgpt"',
        'approval_policy="never"',
        "analytics.enabled=false",
        'model_reasoning_effort="low"',
    ):
        args.extend(("-c", option))
    return args


def check_profile(profile: Path) -> None:
    # Codex 0.174 still reads these instructions with project_doc_max_bytes=0.
    # Inspect only their presence/size. Never inspect auth or copy an account home.
    for name in ("AGENTS.md", "AGENTS.override.md"):
        path = profile / name
        if path.exists() and path.stat().st_size:
            raise RuntimeError("global_instructions_not_isolated")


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


def metadata(
    cwd: Path,
    methods: list[tuple[str, dict[str, object]]],
    *,
    env: dict[str, str] | None = None,
    binary: str | None = None,
    options: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    binary = binary or shutil.which("codex.exe") or shutil.which("codex")
    if binary is None:
        raise RuntimeError("codex_unavailable")
    allowed = {"account/read", "account/rateLimits/read", "thread/read", "thread/turns/list"}
    if any(method not in allowed for method, _ in methods):
        raise ValueError("unsupported metadata method")
    with subprocess.Popen(
        [binary, "app-server", "--stdio", *options],
        cwd=cwd,
        env=product_env() if env is None else env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as proc:
        close_tree = death_job(proc) if os.name == "nt" else proc.kill
        watchdog = Timer(18, proc.kill)
        watchdog.start()
        try:
            assert proc.stdin and proc.stdout
            result = []
            for i, (method, params) in enumerate(
                [
                    (
                        "initialize",
                        {
                            "clientInfo": {"name": "eureka-c1", "version": "1"},
                            "capabilities": {"experimentalApi": True},
                        },
                    ),
                    *methods,
                ],
                1,
            ):
                proc.stdin.write(json.dumps(dict(method=method, params=params, id=i)) + "\n")
                proc.stdin.flush()
                for line in proc.stdout:
                    message = json.loads(line)
                    if message.get("id") == i:
                        if "result" not in message:
                            raise RuntimeError("codex_metadata_unavailable")
                        result.append(message["result"])
                        break
                else:
                    raise RuntimeError("codex_metadata_incomplete")
                if i == 1:
                    proc.stdin.write('{"method":"initialized"}\n')
                    proc.stdin.flush()
            return result[1:]
        finally:
            watchdog.cancel()
            close_tree()
            proc.wait(timeout=5)


STANDARD_SUBSCRIPTION = (
    "-c",
    'model_provider="openai"',
    "-c",
    'forced_login_method="chatgpt"',
    "-c",
    'service_tier="default"',
    "--disable",
    "fast_mode",
    "--disable",
    "ultrafast_mode",
)


def account(
    cwd: Path, account_ref: str, *, subscription_binary: str | None = None
) -> dict[str, Any]:
    identity, limit = metadata(
        cwd,
        [("account/read", {"refreshToken": False}), ("account/rateLimits/read", {})],
        binary=subscription_binary,
        options=STANDARD_SUBSCRIPTION if subscription_binary else (),
    )
    acc = identity.get("account") or {}
    snapshot = (limit.get("rateLimitsByLimitId") or {}).get("codex") or {}
    credits = snapshot.get("credits") or {}
    windows = [snapshot[k] for k in ("primary", "secondary") if snapshot.get(k)]
    if subscription_binary and any(
        not isinstance(w, dict) or type(w.get("usedPercent")) is not int for w in windows
    ):
        raise RuntimeError("ordinary_subscription_unverified")
    if (
        acc.get("type") != "chatgpt"
        or acc.get("planType") not in ("prolite", "pro", "plus")
        or limit.get("accountId") != account_ref
        or limit.get("ordinaryUsageAllowed") is not True
        or credits.get("hasCredits") is not False
        or credits.get("unlimited") is not False
        or not windows
        or any(w["usedPercent"] >= 100 for w in windows)
    ):
        raise RuntimeError("subscription_scope_unverified")
    observed = dict(
        account_ref=account_ref,
        plan=acc["planType"],
        ordinary_usage_allowed=True,
        has_credits=False,
        windows=windows,
        checked_at=datetime.now(UTC).isoformat(),
    )
    if subscription_binary:
        if (
            snapshot.get("limitId") != "codex"
            or snapshot.get("planType") != acc["planType"]
            or snapshot.get("spendControlReached") is not False
            or "rateLimitReachedType" not in snapshot
            or snapshot["rateLimitReachedType"] is not None
            or credits.get("balance") != "0"
            or any(
                type(w.get("usedPercent")) is not int
                or not 0 <= w["usedPercent"] < 100
                or type(w.get("resetsAt")) is not int
                or w["resetsAt"] <= datetime.now(UTC).timestamp()
                or type(w.get("windowDurationMins")) is not int
                or w["windowDurationMins"] <= 0
                for w in windows
            )
        ):
            raise RuntimeError("ordinary_subscription_unverified")
        observed.update(
            source="codex_account_and_rate_limits",
            login_type=acc["type"],
            limit_id=snapshot["limitId"],
            credit_balance=credits["balance"],
            unlimited_credits=credits["unlimited"],
            spend_control_reached=snapshot["spendControlReached"],
            rate_limit_reached_type=snapshot["rateLimitReachedType"],
            auto_reload=None,
        )
    return observed
