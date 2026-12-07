from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

with pytest.MonkeyPatch.context() as workspace:
    workspace.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from tools.check_wp04_history import Snapshot, reconcile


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
        {"event": "observed", "observations": [reading]},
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
                "bounded_study": {
                    "run_ref": ref(102),
                    "previous_version_ref": ref(i) if i else None,
                    "round_number": int(i > 0),
                    "permission": {
                        "status": "engineering_only",
                        "grant_ref": None,
                        "calls_used": None,
                        "deadline": None,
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
