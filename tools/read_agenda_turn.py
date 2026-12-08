"""Read one previously authorized Codex turn for local proposal replay; never submit a turn."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

from orca_c1_client import metadata


def capture(workspace: Path, thread: UUID, turn: UUID, prompt: str) -> dict[str, str]:
    # Verify the thread ownership before requesting any message contents.
    (summary,) = metadata(workspace, [("thread/read", {"threadId": str(thread)})])
    header = summary["thread"]
    if (
        header["id"] != str(thread)
        or Path(header["cwd"]).resolve() != workspace.resolve()
        or not isinstance(header.get("model"), str)
        or not header["model"]
    ):
        raise ValueError("unbound Codex thread")
    (page,) = metadata(
        workspace,
        [("thread/turns/list", {"threadId": str(thread), "itemsView": "full", "limit": 2})],
    )
    turns = page["data"]
    if (
        page.get("nextCursor")
        or len(turns) != 1
        or turns[0]["id"] != str(turn)
        or turns[0]["status"] != "completed"
    ):
        raise ValueError("original turn receipt unavailable")
    items: list[dict[str, Any]] = turns[0]["items"]
    # Reasoning items are not inputs or outputs. Never persist their content.
    messages = [i for i in items if i["type"] != "reasoning"]
    if [i["type"] for i in messages] != ["userMessage", "agentMessage"]:
        raise ValueError("a single tool-free user and final message are required")
    user, reply = messages
    blocks = user["content"]
    if (
        len(blocks) != 1
        or blocks[0].get("type") != "text"
        or blocks[0].get("text") != prompt
        or reply.get("phase") not in (None, "final_answer")
    ):
        raise ValueError("frozen prompt mismatch")
    answer = reply["text"]
    if not isinstance(answer, str) or not 0 < len(answer.encode()) <= 65536:
        raise ValueError("missing or oversized Codex response")
    content = json.dumps(
        dict(
            thread_ref=str(thread),
            turn_ref=str(turn),
            model=header["model"],
            prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
            answer=answer,
        ),
        separators=(",", ":"),
    )
    return dict(format="codex_thread_read", content=content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path, help="Dedicated authorized research workspace")
    parser.add_argument("thread", type=UUID)
    parser.add_argument("turn", type=UUID)
    args = parser.parse_args()
    raw = sys.stdin.buffer.read(524289)
    if len(raw) > 524288:
        raise ValueError("oversized frozen input")
    prompt = json.loads(raw)["prompt"]
    print(json.dumps(capture(args.workspace, args.thread, args.turn, prompt)))


if __name__ == "__main__":
    main()
