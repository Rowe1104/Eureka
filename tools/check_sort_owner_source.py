"""Read-only check of a private Owner decision against an independent current Orca Item export.

The expected question digest and affirmative option come from the reviewed pre-answer question.
This tool cannot issue an approval, attest to client safeguards, open a study or start a turn.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

STUDY_ID = "3bd1c8f0-6cf8-4517-b459-5f7b081ca41f"
# Exact pair independently read from the private Item. The Owner clarified the
# subscription route for the existing release. Neither event opens a new window.
SUBSCRIPTION_CLARIFICATION = "ad673f2f831166f53f107726b7fd886d739b2a1a58c62f1a46505815d4d38230"


def question_digest(data: dict[str, Any]) -> str:
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_source(
    view: dict[str, Any], source: dict[str, Any], question_sha256: str, affirmative: str
) -> None:
    item = view["result"]["item"]
    events = view["result"]["events"]
    if (
        view.get("ok") is not True
        or view["result"].get("nextCursor")
        or item["number"] != 132
        or item["status"] != "in_progress"
        or not events
        or events[-1]["id"] != item["lastEventId"]
        or source["item"] != 132
        or source["study"] != STUDY_ID
    ):
        raise ValueError("incomplete or inactive Item 132")
    numbers = [int(event["id"].removeprefix("e")) for event in events]
    if numbers != sorted(set(numbers)):
        raise ValueError("duplicate or unordered event")
    positions = {event["id"]: i for i, event in enumerate(events)}
    question_position = positions.get(source["question_event"])
    answer_position = positions.get(source["answer_event"])
    if question_position is None or answer_position is None or question_position >= answer_position:
        raise ValueError("missing question or subsequent decision")
    question, answer = events[question_position], events[answer_position]
    data = question["data"]
    questions = data["ask"]["questions"]
    if (
        question["kind"] != "commented"
        or len(questions) != 1
        or [option["label"] for option in questions[0]["options"]].count(affirmative) != 1
        or question_digest(data) != question_sha256
        or source["question_context"] != data
    ):
        raise ValueError("question scope or option mismatch")
    issued_at = datetime.fromisoformat(source["issued_at"])
    event_time = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=answer["at"])
    if (
        answer["kind"] != "commented"
        or source["actor_kind"] != "owner"
        or answer["actor"]["kind"] != "owner"
        or answer["data"].get("answers") != question["id"]
        or answer["data"].get("text") != affirmative
        or source["answer"] != affirmative
        or issued_at != event_time
    ):
        raise ValueError("missing matching Owner release")
    for event in events[answer_position + 1 :]:
        if event["actor"]["kind"] != "owner":
            continue
        if (
            question["id"] == "e1581"
            and answer["id"] == "e1584"
            and event["id"] == "e1596"
            and "e1590" in positions
            and question_digest({"question": events[positions["e1590"]], "answer": event})
            == SUBSCRIPTION_CLARIFICATION
        ):
            continue
        if (
            event["kind"] == "status"
            and event["data"].get("cause") == "answer"
            and event["data"].get("from") == "needs_you"
            and event["data"].get("to") == "in_progress"
        ):
            continue
        raise ValueError("later Owner activity requires current decision review")


def verify_binding(
    view: dict[str, Any],
    source: dict[str, Any],
    raw: bytes,
    deployment: dict[str, Any],
    goal: bytes,
) -> str:
    """Call after verify_source. Use the actual deployed identifiers and approved goal bytes."""
    item, events = view["result"]["item"], view["result"]["events"]
    digest = hashlib.sha256(raw).hexdigest()
    pattern = re.compile(r"(?m)^c2-approval\.json SHA-256=([a-f0-9]{64})\r?$")
    pins: list[tuple[dict[str, Any], str]] = []
    for event in events:
        actor = event["actor"]
        if (
            event["kind"] == "commented"
            and actor.get("kind") == "bot"
            and actor.get("botId") == item["owner"]["botId"]
            and actor.get("chatId") == item["chat"]["id"]
        ):
            pins.extend((event, pin) for pin in pattern.findall(event["data"].get("text", "")))
    if len(pins) != 1 or pins[0][1] != digest:
        raise ValueError("missing, ambiguous or different coordinator pin")
    pin_event = pins[0][0]
    approved = json.loads(raw)
    expected = {
        "schema_version": "sort-c2-approval@1",
        "item": 132,
        "decision": "owner_c2_released",
        "owner_event": source["answer_event"],
        "study": STUDY_ID,
        "project": deployment["project"],
        "goal": deployment["goal"],
        "candidate": deployment["candidate"],
        "runtime_image": deployment["runtime_image"],
        "goal_sha256": hashlib.sha256(goal).hexdigest(),
        "account_ref": deployment["account_ref"],
        "protocol": "bounded-study@3",
        "science_protocol_blob": "9ac0644f4251415f157f501d089aafa6d8ef8384",
        "client": "local_orca_codex_cli",
        "client_version": "0.174.0",
        "client_sha256": deployment["client_sha256"],
        "model": "gpt-6.2-astra",
        "destination": "existing_chatgpt_subscription",
        "inputs": "approved_goal_development_readings_prior_proposal_and_result_provenance",
        "submission_limit": 2,
        "intervention_limit": 2,
        "window_seconds": 1800,
        "start_rule": "first_committed_open",
        "incremental_cost_limit": 0,
        "stop_rule": "owner_withdrawal_grant_revocation_deadline_unknown_or_budget",
    }
    if set(approved) != {*expected, "issued_at", "start_by"} or any(
        type(approved[key]) is not type(value) or approved[key] != value
        for key, value in expected.items()
    ):
        raise ValueError("approval scope or deployed binding mismatch")
    issued = datetime.fromisoformat(approved["issued_at"])
    start_by = datetime.fromisoformat(approved["start_by"])
    opened = datetime.fromisoformat(deployment["opened_at"])
    pin_time = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=pin_event["at"])
    if (
        issued != datetime.fromisoformat(source["issued_at"])
        or int(pin_event["id"][1:]) <= int(source["answer_event"][1:])
        or not issued <= pin_time <= opened <= start_by
    ):
        raise ValueError("approval or pin did not precede an eligible opening")
    if datetime.fromisoformat(deployment["deadline"]) != opened + timedelta(seconds=1800):
        raise ValueError("deadline differs from first committed opening plus 1800 seconds")
    return digest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("item_export", type=Path)
    parser.add_argument("owner_source", type=Path)
    parser.add_argument("--question-sha256", required=True)
    parser.add_argument("--affirmative-option", required=True)
    parser.add_argument("--binding", nargs=3, type=Path, metavar=("APPROVAL", "DEPLOYMENT", "GOAL"))
    args = parser.parse_args()
    item = json.loads(args.item_export.read_bytes())
    raw = args.owner_source.read_bytes()
    source = json.loads(raw)
    verify_source(item, source, args.question_sha256, args.affirmative_option)
    result = {
        "matched_owner_event": source["answer_event"],
        "through_item_event": item["result"]["item"]["lastEventId"],
        "owner_source_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if args.binding:
        approval, deployment, goal = args.binding
        result["matched_approval_sha256"] = verify_binding(
            item,
            source,
            approval.read_bytes(),
            json.loads(deployment.read_bytes()),
            goal.read_bytes(),
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
