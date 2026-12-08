import hashlib
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

with pytest.MonkeyPatch.context() as workspace:
    workspace.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tools.check_sort_owner_source import (
        STUDY_ID,
        question_digest,
        verify_binding,
        verify_source,
    )


def test_only_reviewed_subscription_clarification_preserves_original_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view, source, digest = evidence()
    result = view["result"]
    original_question, original_answer, status = result["events"]
    original_question["id"], original_answer["id"], status["id"] = "e1581", "e1584", "e1585"
    original_answer["data"]["answers"] = "e1581"
    source.update(question_event="e1581", answer_event="e1584")
    prompt: dict[str, Any] = {
        "id": "e1590",
        "kind": "commented",
        "actor": {"kind": "bot"},
        "data": {"text": "mode?"},
    }
    decision: dict[str, Any] = {
        "id": "e1596",
        "kind": "commented",
        "actor": {"kind": "owner"},
        "data": {"answers": "e1590", "text": "subscription only"},
    }
    result["events"].extend([prompt, decision])
    result["item"]["lastEventId"] = "e1596"
    monkeypatch.setattr(
        "tools.check_sort_owner_source.SUBSCRIPTION_CLARIFICATION",
        question_digest({"question": prompt, "answer": decision}),
    )
    verify_source(view, source, digest, "allow")
    for event in (prompt, decision):
        text = event["data"]["text"]
        event["data"]["text"] = "changed"
        with pytest.raises(ValueError, match="later Owner activity"):
            verify_source(view, source, digest, "allow")
        event["data"]["text"] = text
    result["events"].append({**decision, "id": "e1598", "data": {"text": "stop"}})
    result["item"]["lastEventId"] = "e1598"
    with pytest.raises(ValueError, match="later Owner activity"):
        verify_source(view, source, digest, "allow")


def evidence() -> tuple[dict[str, Any], dict[str, Any], str]:
    data = {
        "text": "Synthetic limited use",
        "ask": {"questions": [{"options": [{"label": "allow"}, {"label": "hold"}]}]},
    }
    view: dict[str, Any] = {
        "ok": True,
        "result": {
            "item": {"number": 132, "status": "in_progress", "lastEventId": "e3"},
            "events": [
                {"id": "e1", "actor": {"kind": "bot"}, "kind": "commented", "data": data},
                {
                    "id": "e2",
                    "kind": "commented",
                    "actor": {"kind": "owner"},
                    "at": 1234,
                    "data": {"answers": "e1", "text": "allow"},
                },
                {
                    "id": "e3",
                    "actor": {"kind": "owner"},
                    "kind": "status",
                    "data": {"from": "needs_you", "to": "in_progress", "cause": "answer"},
                },
            ],
        },
    }
    source = {
        "item": 132,
        "study": STUDY_ID,
        "issued_at": "1970-01-01T00:00:01.234Z",
        "actor_kind": "owner",
        "question_event": "e1",
        "answer_event": "e2",
        "answer": "allow",
        "question_context": deepcopy(data),
    }
    return view, source, question_digest(data)


def test_compare_question_owner_time_and_later_history() -> None:
    view, source, digest = evidence()
    verify_source(view, source, digest, "allow")
    with pytest.raises(ValueError, match="question scope"):
        verify_source(view, source, "0" * 64, "allow")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("answer_event", "e9"),
        ("actor_kind", "bot"),
        ("answer", "hold"),
        ("issued_at", "2000-01-01"),
    ],
)
def test_changed_private_source(field: str, value: str) -> None:
    view, source, digest = evidence()
    source[field] = value
    with pytest.raises(ValueError):
        verify_source(view, source, digest, "allow")


@pytest.mark.parametrize("case", ["owner", "denied", "later", "page", "tail", "scope", "duplicate"])
def test_insufficient_or_changed_item(case: str) -> None:
    view, source, digest = evidence()
    result = view["result"]
    ask, answer, status = result["events"]
    if case == "owner":
        answer["actor"]["kind"] = "bot"
    elif case == "denied":
        answer["data"]["text"] = "hold"
    elif case == "later":
        status.update(kind="commented", data={"text": "withdrawn"})
    elif case == "page":
        result["nextCursor"] = "e3"
    elif case == "tail":
        result["item"]["lastEventId"] = "e4"
    elif case == "scope":
        ask["data"]["text"] += " additional use"
    else:
        result["events"].append(status)
    with pytest.raises(ValueError):
        verify_source(view, source, digest, "allow")


def binding() -> tuple[dict[str, Any], dict[str, Any]]:
    deployment = {
        "project": "00000000-0000-4000-8000-000000000001",
        "goal": "00000000-0000-4000-8000-000000000002",
        "candidate": "a" * 40,
        "runtime_image": "sha256:" + "b" * 64,
        "client_sha256": "c" * 64,
        "account_ref": "fixture",
        "opened_at": "1970-01-01T00:01:00Z",
        "deadline": "1970-01-01T00:31:00Z",
    }
    approval = {
        **{key: deployment[key] for key in ("project", "goal", "candidate", "account_ref")},
        "schema_version": "sort-c2-approval@1",
        "item": 132,
        "decision": "owner_c2_released",
        "owner_event": "e2",
        "issued_at": "1970-01-01T00:00:01.234Z",
        "start_by": "1970-01-01T00:02:00Z",
        "study": STUDY_ID,
        "protocol": "bounded-study@3",
        "science_protocol_blob": "9ac0644f4251415f157f501d089aafa6d8ef8384",
        "client": "local_orca_codex_cli",
        "client_version": "0.174.0",
        "client_sha256": deployment["client_sha256"],
        "runtime_image": deployment["runtime_image"],
        "model": "gpt-6.2-astra",
        "destination": "existing_chatgpt_subscription",
        "inputs": "approved_goal_development_readings_prior_proposal_and_result_provenance",
        "goal_sha256": hashlib.sha256(b"goal").hexdigest(),
        "submission_limit": 2,
        "intervention_limit": 2,
        "window_seconds": 1800,
        "start_rule": "first_committed_open",
        "incremental_cost_limit": 0,
        "stop_rule": "owner_withdrawal_grant_revocation_deadline_unknown_or_budget",
    }
    return approval, deployment


@pytest.mark.parametrize(
    "case",
    ["ok", "missing_pin", "foreign_pin", "goal", "candidate", "project", "late", "budget", "clock"],
)
def test_join_owner_pin_to_actual_opening(case: str) -> None:
    view, source, digest = evidence()
    approval, deployment = binding()
    if case == "budget":
        approval["intervention_limit"] = 3
    raw = json.dumps(approval).encode()
    pin = hashlib.sha256(raw).hexdigest()
    result = view["result"]
    result["item"].update(owner={"botId": "bot"}, chat={"id": "chat"}, lastEventId="e4")
    result["events"].append(
        {
            "kind": "commented",
            "id": "e4",
            "at": 2000,
            "actor": {"kind": "bot", "botId": "bot", "chatId": "chat"},
            "data": {"text": "c2-approval.json SHA-256=" + pin},
        }
    )
    goal = b"goal"
    if case == "missing_pin":
        result["events"][-1]["data"]["text"] = pin
    elif case == "foreign_pin":
        result["events"][-1]["actor"]["chatId"] = "other"
    elif case == "goal":
        goal += b"!"
    elif case in ("project", "candidate"):
        deployment[case] = "other"
    elif case == "late":
        deployment["opened_at"] = "1970-01-01T00:02:01Z"
    elif case == "clock":
        deployment["deadline"] = "1970-01-01T00:32:00Z"
    verify_source(view, source, digest, "allow")
    if case == "ok":
        assert verify_binding(view, source, raw, deployment, goal) == pin
    else:
        with pytest.raises(ValueError):
            verify_binding(view, source, raw, deployment, goal)
