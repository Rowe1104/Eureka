"""Engineering records only. Never consumed by the real study."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import pytest

with pytest.MonkeyPatch.context() as workspace:
    workspace.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tools.check_sort_native_turn import NativeTurn, sha256
    from tools.check_sort_owner_source import STUDY_ID
    from tools.check_sort_rounds import reconcile


def synthetic_history() -> tuple[dict[str, Any], list[NativeTurn], list[dict[str, Any]]]:
    start = datetime(2000, 1, 1, tzinfo=UTC)
    permission = {
        "submission_limit": 2,
        "intervention_limit": 2,
        "time_limit_seconds": 1800,
        "opened_at": start.isoformat(),
        "deadline": (start + timedelta(minutes=30)).isoformat(),
        "candidate": "a" * 40,
    }
    initial = [{"trial": {"length": 2, "order": "ascending"}, "comparisons": 1}]
    pg: dict[str, Any] = {
        "run_ref": STUDY_ID,
        "goal": "goal",
        "project": "project",
        "candidate": "a" * 40,
        "source": {"sha256": sha256(b"fixture"), "id": "artifact", "version": "version"},
        "baseline_ref": "baseline",
        "records": [],
        "goal_text": "fixture goal",
    }
    rows = pg["records"]
    turns, launches = [], []
    source: dict[str, Any] | None = None
    previous_plan: dict[str, Any] | None = None
    usage = {
        "input_tokens": 2,
        "cached_input_tokens": 0,
        "output_tokens": 1,
        "reasoning_output_tokens": 0,
    }
    for number in (1, 2):
        trial = {"length": number + 2, "order": "ascending"}
        plan = {
            "trial": trial,
            "question": "fixture",
            "explanation": "first",
            "rival": "second",
            "falsifier": "miss",
            "predicted": 2,
            "rival_predicted": 3,
        }
        reading = {"trial": trial, "comparisons": 2}
        facts: dict[str, Any] = {"goal": "fixture goal", "observations": initial}
        answer = dict(plan)
        why = None
        marker = "\nGoal and measurements:\n"
        if source:
            facts = {
                "goal": "fixture goal",
                "initial_readings": initial,
                "prior_proposal": previous_plan,
                "actual": source["actual"],
                "measured_version": source["measured_version"],
                "frozen_version": source["frozen_version"],
                "program_object_version": "version",
                "program_artifact": "artifact",
                "program_sha256": sha256(b"fixture"),
            }
            why = "synthetic rationale"
            answer.update(
                measured_version=source["measured_version"], observed_comparisons=2, rationale=why
            )
            marker = "\nResearch data:\n"
        request = "fixture" + marker + json.dumps(facts)
        response = json.dumps(answer)
        native = {
            "request_sha256": sha256(request.encode()),
            "response_sha256": sha256(response.encode()),
            "model": "gpt-6.2-astra",
            "thread": f"thread-{number}",
            "turn": f"turn-{number}",
            "started_at": (start + timedelta(seconds=len(rows) + 3)).isoformat(),
            "ended_at": (start + timedelta(seconds=len(rows) + 3)).isoformat(),
            "native_turn_token_usage": usage,
        }
        turns.append(NativeTurn(request, response, native))
        receipt: dict[str, Any] = {
            "request_ref": str(uuid5(UUID(STUDY_ID), f"submission-{number}")),
            "request_sha256": native["request_sha256"],
            "state": "not_submitted",
        }

        def add(
            event: str,
            *,
            number: int = number,
            receipt: dict[str, Any] = receipt,
            source: dict[str, Any] | None = source,
            why: str | None = why,
            **facts: Any,
        ) -> str:
            ref = f"v{len(rows) + 1}"
            rows.append(
                {
                    "ref": ref,
                    "at": (start + timedelta(seconds=len(rows) + 1)).isoformat(),
                    "transaction": len(rows) + 1,
                    "study": {
                        "schema_version": "bounded-study@3",
                        "run_ref": STUDY_ID,
                        "round_number": number,
                        "permission": permission,
                        "turn": dict(receipt),
                        "previous_version_ref": rows[-1]["ref"] if rows else "baseline",
                        "prior_result": source,
                        "rationale": why,
                        "detail": {"event": event, **facts},
                    },
                }
            )
            return ref

        if number == 1:
            add("observed", observations=initial)
        else:
            add("orca_turn")
        receipt["state"] = "reserved"
        slot = add("orca_turn")
        launches.append(
            {"reserved_version": slot, "launch": {"at": rows[-1]["at"], "terminal": "local"}}
        )
        receipt.update(
            state="answered",
            confirmed_submissions=1,
            slots_consumed=1,
            thread_ref=native["thread"],
            turn_ref=native["turn"],
            actual_model=native["model"],
            orca_terminal_ref="local",
            response_sha256=native["response_sha256"],
            usage={**usage, "incremental_cost": 0},
        )
        add("orca_turn")
        frozen = add("proposed", proposal=plan)
        add("measurement_reserved", frozen_version=frozen)
        measured = add("observed", observations=[reading])
        add("judged", judgment={"actual": reading, "proposal": plan, "verdict": "primary_only"})
        if number == 2:
            add("waiting", reason="two_round_budget_exhausted")
        source = {
            "measured_version": measured,
            "frozen_version": frozen,
            "artifact": "artifact",
            "object_version": "version",
            "source_sha256": sha256(b"fixture"),
            "actual": reading,
        }
        previous_plan = plan
    return pg, turns, launches


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "original_answer",
        "same_transaction",
        "prior",
        "reuse",
        "receipt",
        "content",
        "projection",
        "double",
    ],
)
def test_completed_chain_or_specific_failure(case: str) -> None:
    pg, turns, launches = synthetic_history()
    rows = pg["records"]
    blob = b"fixture"
    if case == "original_answer":
        turns[1] = NativeTurn(turns[1].request, turns[0].answer, turns[1].evidence)
    elif case == "same_transaction":
        rows[5]["transaction"] = rows[3]["transaction"]
    elif case == "prior":
        rows[-1]["study"]["prior_result"]["measured_version"] = "unrelated"
    elif case == "reuse":
        turns[1].evidence["turn"] = turns[0].evidence["turn"]
    elif case == "receipt":
        rows[-1]["study"]["turn"]["usage"] = {"input_tokens": 1000}
    elif case == "content":
        blob += b"modified"
    elif case == "double":
        rows[-1]["study"]["detail"] = {"event": "observed", "observations": []}
    studio = {key: pg[key] for key in ("project", "goal", "candidate", "run_ref")}
    studio["records"] = [{"ref": row["ref"], "study": deepcopy(row["study"])} for row in rows]
    if case == "projection":
        studio["records"].pop()
    if case == "match":
        result = reconcile(pg, studio, turns, launches, blob)
        assert result == {
            "matched_native_submissions": 2,
            "matched_new_measurements": 2,
            "verdicts": ["primary_only", "primary_only"],
        }
    else:
        with pytest.raises((ValueError, KeyError)):
            reconcile(pg, studio, turns, launches, blob)
