"""Inspect one explicitly selected private Codex rollout. Read-only and digest-only CLI output."""

import argparse
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def one(records: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    selected = [row for row in records if row["type"] == kind]
    if len(selected) != 1:
        raise ValueError(f"expected one {kind}")
    return selected[0]


@dataclass(frozen=True)
class NativeTurn:
    request: str
    answer: str
    evidence: dict[str, Any]


def read_native(raw: bytes, thread: UUID, turn: UUID, workspace: Path) -> NativeTurn:
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    meta = one(rows, "session_meta")["payload"]
    context = one(rows, "turn_context")["payload"]
    meter = one(rows, "token_usage_record")["payload"]
    if (
        meta["id"] != str(thread)
        or meter["thread_id"] != str(thread)
        or any(payload["turn_id"] != str(turn) for payload in (context, meter))
        or context["model"] != meter["model"]
        or Path(meta["cwd"]).resolve() != workspace.resolve()
        or Path(context["cwd"]).resolve() != workspace.resolve()
    ):
        raise ValueError("native thread, turn, model or neutral workspace mismatch")
    if context["approval_policy"] != "never" or context["sandbox_policy"]["type"] != "read-only":
        raise ValueError("unexpected native approval or sandbox policy")

    messages: list[tuple[str, str]] = []
    advertised: list[str] = []
    for row in rows:
        if row["type"] != "response_item":
            continue
        payload = row["payload"]
        if payload["type"] == "additional_tools":
            # A recorded declaration is distinct from an executed tool or a wire-level tool list.
            for group in payload["tools"]:
                if group.get("type") != "namespace":
                    raise ValueError("unreviewed tool declaration format")
                advertised.extend(f"{group['name']}.{tool['name']}" for tool in group["tools"])
        elif payload["type"] == "message":
            role = payload["role"]
            if role not in {"developer", "system", "user", "assistant"}:
                raise ValueError("unreviewed message role")
            expected = "output_text" if role == "assistant" else "input_text"
            if not payload["content"] or any(p["type"] != expected for p in payload["content"]):
                raise ValueError("unreviewed message content")
            messages.append((role, "".join(p["text"] for p in payload["content"])))
        elif payload["type"] != "reasoning":
            raise ValueError("tool activity or unreviewed response item")

    user = [message for role, message in messages if role == "user"]
    assistant = [message for role, message in messages if role == "assistant"]
    if (
        len(user) != 2
        or not user[0].startswith("<environment_context>")
        or len(assistant) != 1
        or messages[-2:] != [("user", user[1]), ("assistant", assistant[0])]
    ):
        raise ValueError("ambiguous product request or answer")
    request, answer = user[1], assistant[0]

    events = [row for row in rows if row["type"] == "event_msg"]
    for event in events:
        data = event["payload"]
        if data["type"] == "item_completed" and data["item"]["type"] in {
            "UserMessage",
            "AgentMessage",
            "Reasoning",
        }:
            continue
        if data["type"] not in {
            "task_started",
            "task_complete",
            "thread_settings_applied",
            "token_count",
        }:
            raise ValueError("tool activity or unreviewed native event")
    starts = [row for row in events if row["payload"]["type"] == "task_started"]
    ends = [row for row in events if row["payload"]["type"] == "task_complete"]
    if len(starts) != 1 or len(ends) != 1:
        raise ValueError("expected one completed native task")
    start, end = starts[0], ends[0]
    if (
        start["payload"]["turn_id"] != str(turn)
        or end["payload"]["turn_id"] != str(turn)
        or end["payload"]["last_agent_message"] != answer
        or datetime.fromisoformat(start["timestamp"]) > datetime.fromisoformat(end["timestamp"])
    ):
        raise ValueError("native task completion or answer mismatch")
    usage = meter["turn_token_usage"]
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
        if type(usage.get(key)) is not int or usage[key] < 0:
            raise ValueError("missing or invalid whole-turn token receipt")
    return NativeTurn(
        request,
        answer,
        {
            "rollout_sha256": sha256(raw),
            "thread": str(thread),
            "turn": str(turn),
            "model": context["model"],
            "started_at": start["timestamp"],
            "ended_at": end["timestamp"],
            "request_sha256": sha256(request.encode()),
            "response_sha256": sha256(answer.encode()),
            "native_turn_token_usage": usage,
            "additional_tool_names": sorted(set(advertised)),
            "context_sha256": [
                sha256(text.encode()) for role, text in messages if role in {"system", "developer"}
            ]
            + [sha256(user[0].encode())],
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rollout", type=Path)
    parser.add_argument("--thread", type=UUID, required=True)
    parser.add_argument("--turn", type=UUID, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    record = read_native(args.rollout.read_bytes(), args.thread, args.turn, args.workspace)
    print(json.dumps(record.evidence, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
