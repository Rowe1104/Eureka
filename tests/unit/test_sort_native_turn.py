import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

with pytest.MonkeyPatch.context() as workspace:
    workspace.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tools.check_sort_native_turn import read_native, sha256


def native(workspace: Path) -> list[dict[str, Any]]:
    thread, turn = str(UUID(int=3)), str(UUID(int=7))
    ids = {"model": "fixture", "turn_id": turn}
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "payload": {"id": thread, "cwd": str(workspace)}},
        {
            "type": "turn_context",
            "payload": {
                **ids,
                "cwd": str(workspace),
                "approval_policy": "never",
                "sandbox_policy": {"type": "read-only"},
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "additional_tools",
                "tools": [
                    {"type": "namespace", "name": "fixture", "tools": [{"name": "advertised"}]}
                ],
            },
        },
    ]
    for role, text in [
        ("user", "<environment_context>test</environment_context>"),
        ("user", "private request"),
        ("assistant", "private answer"),
    ]:
        rows.append(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [
                        {
                            "type": "output_text" if role == "assistant" else "input_text",
                            "text": text,
                        }
                    ],
                },
            }
        )
    for when, payload in [
        ("2000-01-01T00:00:01Z", {"type": "task_started"}),
        ("2000-01-01T00:00:02Z", {"type": "task_complete", "last_agent_message": "private answer"}),
    ]:
        rows.append(
            {"type": "event_msg", "timestamp": when, "payload": {**payload, "turn_id": turn}}
        )
    rows.append(
        {
            "type": "token_usage_record",
            "payload": {
                **ids,
                "thread_id": thread,
                "turn_token_usage": {
                    "input_tokens": 4,
                    "output_tokens": 2,
                    "cached_input_tokens": 0,
                    "reasoning_output_tokens": 1,
                },
            },
        }
    )
    return rows


def encode(rows: list[dict[str, Any]]) -> bytes:
    return b"\n".join(json.dumps(row).encode() for row in rows)


def test_native_summary_retains_declarations_and_digests(tmp_path: Path) -> None:
    raw = encode(native(tmp_path))
    turn = read_native(raw, UUID(int=3), UUID(int=7), tmp_path)
    assert turn.request == "private request"
    assert turn.answer == "private answer"
    assert turn.evidence["additional_tool_names"] == ["fixture.advertised"]
    assert turn.evidence["request_sha256"] == sha256(b"private request")
    assert turn.evidence["response_sha256"] == sha256(b"private answer")
    assert turn.evidence["native_turn_token_usage"]["input_tokens"] == 4
    assert "private" not in json.dumps(turn.evidence)


@pytest.mark.parametrize(
    "case", ["tool", "tool_event", "duplicate", "workspace", "identity", "answer", "usage", "order"]
)
def test_reject_unbound_or_incomplete_native_round(tmp_path: Path, case: str) -> None:
    rows = native(tmp_path)
    if case == "tool":
        rows.append({"type": "response_item", "payload": {"type": "custom_tool_call"}})
    elif case == "tool_event":
        rows.append(
            {
                "type": "event_msg",
                "payload": {"type": "item_completed", "item": {"type": "CommandExecution"}},
            }
        )
    elif case == "duplicate":
        rows.append(rows[4])
    elif case == "workspace":
        rows[0]["payload"]["cwd"] = str(tmp_path / "other")
    elif case == "identity":
        rows[-1]["payload"]["turn_id"] = str(UUID(int=8))
    elif case == "answer":
        rows[-2]["payload"]["last_agent_message"] = "later edit"
    elif case == "order":
        rows[4], rows[5] = rows[5], rows[4]
    else:
        rows[-1]["payload"]["turn_token_usage"]["input_tokens"] = False
    with pytest.raises(ValueError):
        read_native(encode(rows), UUID(int=3), UUID(int=7), tmp_path)
