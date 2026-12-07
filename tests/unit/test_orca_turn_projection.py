"""Synthetic examples of the single-submission projection. No product client is involved."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from pydantic import ValidationError

from eureka.dare.bounded_contracts import (
    OrcaPermission,
    OrcaStudy,
    OrcaTurnEvent,
    OrcaTurnReceipt,
    TurnUsage,
)


def synthetic_reserved_turn() -> OrcaStudy:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return OrcaStudy(
        run_ref=UUID(int=1),
        previous_version_ref=UUID(int=2),
        round_number=0,
        permission=OrcaPermission(deadline=start + timedelta(minutes=30)),
        turn=OrcaTurnReceipt(
            request_ref=UUID(int=3),
            state="reserved",
            slots_consumed=1,
            confirmed_submissions=None,
            account_ref="example-account",
            coverage_ref="example-coverage",
            actual_model=None,
            orca_session_ref=None,
            orca_terminal_ref=None,
            thread_ref=None,
            turn_ref=None,
            reserved_at=start,
            ended_at=None,
            stop_outcome=None,
            request_sha256="a" * 64,
            response_sha256=None,
            usage=TurnUsage(
                input_tokens=None,
                cached_input_tokens=None,
                output_tokens=None,
                reasoning_output_tokens=None,
                backend_requests=None,
                incremental_cost=None,
            ),
        ),
        detail=OrcaTurnEvent(),
    )


def test_unknown_turn_retains_the_slot_and_unknown_request_count() -> None:
    raw = synthetic_reserved_turn().model_dump(mode="json")
    raw["turn"]["state"] = "send_unknown"
    raw["turn"]["stop_outcome"] = "unknown"
    assert OrcaStudy.model_validate(raw).turn.usage.backend_requests is None
    for field in ("slots_consumed", "confirmed_submissions"):
        with pytest.raises(ValidationError):
            OrcaStudy.model_validate({**raw, "turn": {**raw["turn"], field: 0}})


def test_answer_receipt_distinguishes_one_turn_from_provider_calls() -> None:
    raw = synthetic_reserved_turn().model_dump(mode="json")
    raw["turn"].update(
        state="answered",
        confirmed_submissions=1,
        actual_model="example-codex",
        orca_terminal_ref="example-terminal",
        thread_ref="example-thread",
        turn_ref="example-turn",
        ended_at="2026-01-01T00:01:00Z",
        response_sha256="b" * 64,
        stop_outcome="not_needed",
    )
    raw["turn"]["usage"].update(
        input_tokens=32,
        cached_input_tokens=0,
        output_tokens=8,
        reasoning_output_tokens=0,
        incremental_cost=0,
    )
    record = OrcaStudy.model_validate(raw)
    assert record.schema_version == "bounded-study@2"
    assert record.turn.confirmed_submissions == 1 and record.turn.usage.backend_requests is None
