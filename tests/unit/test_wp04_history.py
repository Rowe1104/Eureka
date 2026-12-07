from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import pytest

with pytest.MonkeyPatch.context() as workspace:
    workspace.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tools.check_wp04_history import Snapshot, TransportEvidence, reconcile


def ref(number: int) -> str:
    return str(UUID(int=number))


def history() -> dict[str, Any]:
    trial = {"length": 2, "order": "ascending"}
    reading = {"trial": trial, "comparisons": 1}
    proposal = {
        "question": "fixture",
        "explanation": "left",
        "rival": "right",
        "trial": trial,
        "predicted": 0,
        "rival_predicted": 2,
        "falsifier": "unequal count",
    }
    receipt = {
        "channel": "engineering_double",
        "disposition": "settled",
        "request_ref": ref(10),
        "model": "fixture",
        "account_ref": "fixture",
        "coverage_ref": "fixture",
        "provider_receipt_ref": "fixture",
        "input_tokens": 2,
        "output_tokens": 3,
        "incremental_cost": 0,
    }
    details = [
        {
            "event": "observed",
            "observations": [{"trial": {"length": 3, "order": "ascending"}, "comparisons": 2}],
        },
        {"event": "proposed", "proposal": proposal, "receipt": receipt},
        {"event": "observed", "observations": [reading]},
        {
            "event": "judged",
            "judgment": {"proposal": proposal, "actual": reading, "verdict": "neither"},
        },
        {"event": "waiting", "reason": "fixture", "restart_condition": "fixture", "receipt": None},
    ]
    return {
        "candidate_sha": "b" * 40,
        "project_id": ref(100),
        "goal_ref": ref(101),
        "run_ref": ref(102),
        "records": [
            {
                "version_ref": ref(i + 1),
                "recorded_at": "2026-01-01T00:01:00Z",
                "bounded_study": {
                    "run_ref": ref(102),
                    "schema_version": "bounded-study@1",
                    "previous_version_ref": ref(i) if i else None,
                    "round_number": int(i > 0),
                    "permission": {
                        "status": "engineering_only",
                        "grant_ref": ref(60),
                        "calls_used": int(i > 0),
                        "deadline": "2026-01-01T00:30:00Z" if i else None,
                    },
                    "detail": detail,
                },
            }
            for i, detail in enumerate(details)
        ],
    }


def test_unordered_history_and_separate_counts() -> None:
    payload = history()
    pg = Snapshot.model_validate(payload)
    payload["records"].reverse()
    counts = reconcile(pg, Snapshot.model_validate(payload))
    assert [counts[k] for k in ("observation_rows", "judged_trials", "proposals", "waits")] == [
        2,
        1,
        1,
        1,
    ]
    assert counts["engineering_double_settled"] == 1
    assert counts["initial_observation_rows"] == 1
    assert counts["product_gpt_settled"] == counts["product_gpt_unknown"] == 0


@pytest.mark.parametrize("problem", ["fork", "orphan", "foreign_run", "duplicate", "cycle"])
def test_reject_partial_or_ambiguous_graph(problem: str) -> None:
    data = history()
    rows = data["records"]
    if problem == "foreign_run":
        rows[2]["bounded_study"]["run_ref"] = ref(999)
    elif problem == "duplicate":
        rows.append(rows[1])
    else:
        rows[1]["bounded_study"]["previous_version_ref"] = {
            "fork": None,
            "orphan": ref(999),
            "cycle": rows[-1]["version_ref"],
        }[problem]
    with pytest.raises(ValueError):
        Snapshot.model_validate(data)


@pytest.mark.parametrize("field", ["candidate_sha", "project_id", "goal_ref", "records"])
def test_reject_mixed_exports_and_omitted_tail(field: str) -> None:
    data = history()
    saved = Snapshot.model_validate(data)
    if field == "records":
        data["records"].pop()
    else:
        data[field] = "a" * 40 if field == "candidate_sha" else ref(999)
    with pytest.raises(ValueError, match="differs"):
        reconcile(saved, Snapshot.model_validate(data))


@pytest.mark.parametrize(
    "problem", ["trial", "observation", "proposal", "verdict", "double_charge", "channel"]
)
def test_recompute_even_when_exports_agree(problem: str) -> None:
    data = history()
    details = [row["bounded_study"]["detail"] for row in data["records"]]
    judgment = details[3]["judgment"]
    if problem == "trial":
        judgment["actual"] = {"trial": {"length": 3, "order": "ascending"}, "comparisons": 1}
    elif problem == "observation":
        details[2]["observations"] = [{**judgment["actual"], "comparisons": 3}]
    elif problem == "proposal":
        judgment["proposal"] = {**judgment["proposal"], "question": "replaced"}
    elif problem == "verdict":
        judgment["verdict"] = "primary_only"
    elif problem == "double_charge":
        details[4]["receipt"] = details[1]["receipt"]
    else:
        details[1]["receipt"]["channel"] = "product_gpt"
    same = Snapshot.model_validate(data)
    with pytest.raises(ValueError):
        reconcile(same, same)


@pytest.mark.parametrize("drift", [None, "channel", "account_ref", "model", "disposition"])
def test_same_key_unknown_reconciles_once_without_a_second_dispatch(drift: str | None) -> None:
    data = history()
    records = data["records"]
    proposed = records[1]["bounded_study"]
    settled = proposed["detail"]["receipt"]
    settled["channel"] = "product_gpt"
    initial = {**settled, "disposition": "unknown", "incremental_cost": None}
    waiting = {
        **proposed,
        "permission": {**proposed["permission"], "status": "covered"},
        "detail": {
            "event": "waiting",
            "reason": "receipt lost",
            "restart_condition": "trusted receipt",
            "receipt": initial,
        },
    }
    # Revocation after the dispatch cannot prevent recording its actual cost.
    proposed["permission"]["status"] = "blocked"
    proposed["previous_version_ref"] = ref(50)
    proposed["detail"] = {
        "event": "waiting",
        "reason": "revoked",
        "restart_condition": "new authorization",
        "receipt": settled,
    }
    del records[2:]
    records.insert(1, {"version_ref": ref(50), "bounded_study": waiting})
    if drift == "disposition":
        initial.update(disposition="settled", incremental_cost=0)
    elif drift:
        initial[drift] = "engineering_double" if drift == "channel" else "other"
    snapshot = Snapshot.model_validate(data)
    if drift:
        with pytest.raises(ValueError, match="invalid receipt transition"):
            reconcile(snapshot, snapshot)
    else:
        counts = reconcile(snapshot, snapshot)
        assert counts["product_gpt_settled"] == counts["product_gpt_reconciled"] == 1
        assert counts["product_gpt_unknown"] == counts["engineering_double_settled"] == 0


def orca_history() -> tuple[dict[str, Any], dict[str, Any]]:
    data = history()
    start = "2026-01-01T00:00:00Z"
    end = "2026-01-01T00:01:00Z"
    usage = {
        "input_tokens": 11,
        "cached_input_tokens": 2,
        "output_tokens": 5,
        "reasoning_output_tokens": 1,
        "backend_requests": None,
        "incremental_cost": 0,
    }
    turn = dict(
        request_ref=ref(10),
        state="answered",
        slots_consumed=1,
        confirmed_submissions=1,
        account_ref="fixture",
        coverage_ref="fixture",
        actual_model="fixture",
        orca_session_ref="session",
        orca_terminal_ref=None,
        thread_ref="thread",
        turn_ref="turn",
        reserved_at=start,
        ended_at=end,
        stop_outcome="not_needed",
        request_sha256="e" * 64,
        response_sha256="f" * 64,
        usage=usage,
    )
    for i, row in enumerate(data["records"]):
        row["recorded_at"] = end if i else start
        study = row["bounded_study"]
        study.update(
            schema_version="bounded-study@2",
            permission={"deadline": "2026-01-01T00:30:00Z"},
            turn=turn.copy(),
        )
        if i == 0:
            study["turn"].update(
                state="reserved",
                confirmed_submissions=None,
                ended_at=None,
                turn_ref=None,
                response_sha256=None,
                stop_outcome=None,
                usage=dict.fromkeys(usage),
            )
        if study["detail"]["event"] == "proposed":
            study["detail"]["receipt"].update(
                channel="product_gpt",
                provider_receipt_ref=turn["turn_ref"],
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
            )
    evidence = {
        k: turn[k]
        for k in (
            "request_ref",
            "request_sha256",
            "confirmed_submissions",
            "actual_model",
            "orca_session_ref",
            "orca_terminal_ref",
            "thread_ref",
            "turn_ref",
            "ended_at",
            "response_sha256",
            "stop_outcome",
            "usage",
        )
    }
    evidence.update(
        run_ref=data["run_ref"],
        submit_attempts=[start],
        proposal=data["records"][1]["bounded_study"]["detail"]["proposal"],
    )
    return data, evidence


@pytest.mark.parametrize("backend", [None, 12])
def test_whole_turn_usage_once_for_multiple_versions(backend: int | None) -> None:
    data, evidence = orca_history()
    evidence["usage"]["backend_requests"] = backend
    pg = Snapshot.model_validate(data)
    counts = reconcile(pg, pg, TransportEvidence.model_validate(evidence))
    assert (
        counts["confirmed_submissions"] == counts["slots_consumed"] == counts["judged_trials"] == 1
    )
    assert counts["observed_submit_attempts"] == 1 and counts["backend_requests"] == backend
    assert counts["input_tokens"] == 11 and counts["output_tokens"] == 5


@pytest.mark.parametrize(
    "failure", ["resend", "late", "meter", "answer", "proposal", "reservation"]
)
def test_independent_turn_audit_detects_divergence(failure: str) -> None:
    data, evidence = orca_history()
    if failure == "resend":
        evidence["submit_attempts"] *= 2
    elif failure == "late":
        for row in data["records"][2:]:
            row["recorded_at"] = "2026-01-01T00:30:00Z"
    elif failure == "meter":
        evidence["usage"] = {**evidence["usage"], "output_tokens": 6}
    elif failure == "answer":
        evidence["response_sha256"] = "b" * 64
    elif failure == "proposal":
        evidence["proposal"] = {**evidence["proposal"], "question": "unrelated answer"}
    else:
        data["records"][1]["bounded_study"]["turn"]["request_ref"] = ref(999)
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError):
        reconcile(pg, pg, TransportEvidence.model_validate(evidence))


def test_unknown_send_consumes_only_slot_and_never_implies_a_confirmed_submission() -> None:
    data, _ = orca_history()
    row = data["records"][0]
    next_turn = {**row["bounded_study"]["turn"], "state": "send_unknown", "stop_outcome": "unknown"}
    waiting = {
        **row["bounded_study"],
        "turn": next_turn,
        "previous_version_ref": row["version_ref"],
        "detail": {"event": "orca_turn"},
    }
    data["records"] = [row, {"version_ref": ref(2), "bounded_study": waiting}]
    pg = Snapshot.model_validate(data)
    counts = reconcile(pg, pg)
    assert counts["slots_consumed"] == 1
    assert counts["confirmed_submissions"] is None and counts["backend_requests"] is None
    assert counts["input_tokens"] is None and counts["incremental_cost"] is None
    data["records"].append(
        {
            "version_ref": ref(3),
            "bounded_study": {
                **waiting,
                "previous_version_ref": ref(2),
                "turn": {**next_turn, "state": "reserved"},
            },
        }
    )
    bad = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="replaced"):
        reconcile(bad, bad)


@pytest.mark.parametrize(
    "problem", [None, "omitted", "false_root", "wrong_id", "other_goal", "wrong_parent"]
)
def test_v2_root_uses_previous_exact_project_goal_wait(problem: str | None) -> None:
    data, _ = orca_history()
    goal = UUID(data["goal_ref"])
    run = str(uuid5(goal, "C1-130-e1529"))
    data["run_ref"] = run
    for row in data["records"]:
        row["bounded_study"]["run_ref"] = run
    anchor = history()["records"][-1]
    anchor["version_ref"] = ref(20)
    anchor["recorded_at"] = "2026-01-01T00:00:00Z"
    anchor["bounded_study"]["run_ref"] = str(uuid5(goal, "bounded-study@1/product"))
    anchor["bounded_study"]["permission"]["status"] = "blocked"
    data["records"][0]["bounded_study"]["previous_version_ref"] = anchor["version_ref"]
    data["predecessor"] = anchor
    if problem in {"omitted", "false_root"}:
        del data["predecessor"]
        if problem == "false_root":
            data["records"][0]["bounded_study"]["previous_version_ref"] = None
    elif problem == "wrong_id":
        anchor["version_ref"] = ref(21)
    elif problem == "other_goal":
        anchor["bounded_study"]["run_ref"] = ref(21)
    elif problem == "wrong_parent":
        anchor["bounded_study"]["detail"] = data["records"][0]["bounded_study"]["detail"]
    if problem:
        with pytest.raises(ValueError):
            Snapshot.model_validate(data)
    else:
        snapshot = Snapshot.model_validate(data)
        assert reconcile(snapshot, snapshot)["slots_consumed"] == 1


def test_late_completion_cannot_replace_the_answer_that_authorized_intervention() -> None:
    data, evidence = orca_history()
    late = "2026-01-01T00:31:00Z"
    data["records"][-1]["bounded_study"]["turn"]["ended_at"] = late
    evidence["ended_at"] = late
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="replaced"):
        reconcile(pg, pg, TransportEvidence.model_validate(evidence))


def test_answered_receipt_can_only_fill_unknown_usage() -> None:
    data, evidence = orca_history()
    original = data["records"][-1]
    turn = original["bounded_study"]["turn"]
    enriched = {**turn["usage"], "backend_requests": 12}
    final = {
        **original["bounded_study"],
        "previous_version_ref": original["version_ref"],
        "turn": {**turn, "usage": enriched},
    }
    data["records"].append({"version_ref": ref(88), "bounded_study": final})
    evidence["usage"] = enriched
    pg = Snapshot.model_validate(data)
    assert reconcile(pg, pg, TransportEvidence.model_validate(evidence))["backend_requests"] == 12
    enriched["input_tokens"] += 1
    bad = Snapshot.model_validate(data)
    with pytest.raises(ValueError):
        reconcile(bad, bad, TransportEvidence.model_validate(evidence))


@pytest.mark.parametrize(
    "change", ["submit_after_answer", "account_ref", "coverage_ref", "proposal_receipt"]
)
def test_turn_remains_bound_to_original_time_and_coverage(change: str) -> None:
    data, evidence = orca_history()
    proposed = data["records"][1]["bounded_study"]["detail"]["receipt"]
    if change == "submit_after_answer":
        evidence["submit_attempts"] = ["2026-01-01T00:20:00Z"]
    elif change == "proposal_receipt":
        proposed["provider_receipt_ref"] = "other-turn"
    else:
        for record in data["records"][1:]:
            record["bounded_study"]["turn"][change] = "other"
        proposed[change] = "other"
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError):
        reconcile(pg, pg, TransportEvidence.model_validate(evidence))


@pytest.mark.parametrize("copies", [(1, 2, 3), (2,)])
def test_replayed_scientific_effects_are_rejected_even_with_new_versions(
    copies: tuple[int, ...],
) -> None:
    data, evidence = orca_history()
    records = data["records"]
    for i, original in enumerate(copies):
        records.append(
            {
                **records[original],
                "version_ref": ref(50 + i),
                "bounded_study": {
                    **records[original]["bounded_study"],
                    "previous_version_ref": records[-1]["version_ref"],
                },
            }
        )
    snapshot = Snapshot.model_validate(data)
    with pytest.raises(ValueError):
        reconcile(snapshot, snapshot, TransportEvidence.model_validate(evidence))


@pytest.mark.parametrize("single_turn", [True, False])
def test_proposed_experiment_must_add_a_new_condition(single_turn: bool) -> None:
    data = orca_history()[0] if single_turn else history()
    data["records"][0]["bounded_study"]["detail"]["observations"] = data["records"][2][
        "bounded_study"
    ]["detail"]["observations"]
    snapshot = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="already observed"):
        reconcile(snapshot, snapshot)


@pytest.mark.parametrize("index", [1, 2])
def test_exact_versions_cannot_place_measurement_or_judgment_before_freeze(index: int) -> None:
    data, evidence = orca_history()
    data["records"][index]["recorded_at"] = "2026-01-01T00:20:00Z"
    with pytest.raises(ValueError, match="chronolog"):
        pg = Snapshot.model_validate(data)
        reconcile(pg, pg, TransportEvidence.model_validate(evidence))


def test_unknown_shared_request_prevents_another_dispatch_before_reconciliation() -> None:
    data = history()
    proposed = data["records"][1]["bounded_study"]
    unknown = {
        **proposed["detail"]["receipt"],
        "request_ref": ref(77),
        "disposition": "unknown",
        "incremental_cost": None,
    }
    waiting = {
        **proposed,
        "detail": {
            "event": "waiting",
            "reason": "send_outcome_unknown",
            "restart_condition": "reconcile the original request",
            "receipt": unknown,
        },
    }
    proposed["previous_version_ref"] = ref(30)
    data["records"].insert(1, {"version_ref": ref(30), "bounded_study": waiting})
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="unreconciled"):
        reconcile(pg, pg)


def test_unique_legacy_sends_cannot_exceed_the_authorized_meter() -> None:
    data = history()
    base = data["records"][1]["bounded_study"]
    receipt = base["detail"]["receipt"]
    records = data["records"][:1]
    for i in range(9):
        waiting = {
            "event": "waiting",
            "reason": "no candidate",
            "restart_condition": "new evidence",
            "receipt": {**receipt, "request_ref": ref(1000 + i)},
        }
        records.append(
            {
                "version_ref": ref(10 + i),
                "recorded_at": "2026-01-01T00:01:00Z",
                "bounded_study": {
                    **base,
                    "permission": {**base["permission"], "calls_used": min(i + 1, 8)},
                    "previous_version_ref": records[-1]["version_ref"],
                    "detail": waiting,
                },
            }
        )
    data["records"] = records
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="limit"):
        reconcile(pg, pg)


@pytest.mark.parametrize("late_from", [1, 2])
def test_expired_legacy_window_disallows_proposal_and_intervention(late_from: int) -> None:
    data = history()
    for record in data["records"][late_from:]:
        record["recorded_at"] = "2026-01-01T00:31:00Z"
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="window"):
        reconcile(pg, pg)


@pytest.mark.parametrize("deadline, valid", [("00:31:00", True), ("00:31:01", False)])
def test_legacy_proposal_starts_at_or_after_the_first_reservation(
    deadline: str, valid: bool
) -> None:
    data = history()
    for record in data["records"][1:]:
        record["bounded_study"]["permission"]["deadline"] = f"2026-01-01T{deadline}Z"
    pg = Snapshot.model_validate(data)
    if valid:
        assert reconcile(pg, pg)["judged_trials"] == 1
    else:
        with pytest.raises(ValueError, match="window"):
            reconcile(pg, pg)


@pytest.mark.parametrize("error", ["after_send", "missing_reservation", "confirmed_at_reservation"])
def test_submission_requires_an_existing_durable_reservation(error: str) -> None:
    data, evidence = orca_history()
    first = data["records"][0]
    if error == "after_send":
        first["recorded_at"] = "2026-01-01T00:00:30Z"
    elif error == "missing_reservation":
        first["bounded_study"]["turn"] = data["records"][1]["bounded_study"]["turn"].copy()
        first["recorded_at"] = "2026-01-01T00:01:00Z"
    else:
        first["bounded_study"]["turn"]["confirmed_submissions"] = 1
    pg = Snapshot.model_validate(data)
    with pytest.raises(ValueError, match="reservation"):
        reconcile(pg, pg, TransportEvidence.model_validate(evidence))


def test_delayed_legacy_settlement_is_recorded_without_running_an_experiment() -> None:
    data = history()
    data["records"] = data["records"][:2]
    record = data["records"][-1]
    record["recorded_at"] = "2026-01-01T00:31:00Z"
    old = record["bounded_study"]["detail"]
    record["bounded_study"]["detail"] = {
        "event": "waiting",
        "reason": "expired",
        "restart_condition": "authorization",
        "receipt": old["receipt"],
    }
    pg = Snapshot.model_validate(data)
    counts = reconcile(pg, pg)
    assert (
        counts["engineering_double_settled"] == 1
        and counts["judged_trials"] == counts["proposals"] == 0
    )
