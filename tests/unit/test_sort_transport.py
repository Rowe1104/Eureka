import importlib
import json
from pathlib import Path

import pytest


def test_research_bridge_accepts_text_and_rejects_tool_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_sort_study")
    header = {"type": "turn.started"}
    answer = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": "arbitrary declarative answer"},
    }
    for case in (
        "command_execution",
        "mcp_tool_call",
        "collab_tool_call",
        "file_change",
        "web_search",
        "unknown",
    ):
        tool = {"type": "item.completed", "item": {"type": case}}
        with pytest.raises(ValueError, match="unexpected_research_client_activity"):
            bridge.verify_text_turn(
                b"\n".join(json.dumps(r).encode() for r in (header, tool, answer))
            )
    bridge.verify_text_turn(b"\n".join(json.dumps(r).encode() for r in (header, answer)))
