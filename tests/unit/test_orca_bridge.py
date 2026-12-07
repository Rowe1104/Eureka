"""Reproduce loss at each side of the native/DARE reservation and delivery boundary."""

import importlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest


def test_lost_reservation_ack_reuses_exact_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_orca_c1")
    journal = bridge.TrialJournal(tmp_path)
    evidence = dict(request_sha256="1" * 64, account_ref="test", coverage_ref="2" * 64)
    opened: dict[str, Any] = {
        "study": {
            "run_ref": "trial",
            "turn": {"state": "not_submitted", "request_ref": "req", **evidence},
        }
    }
    committed = {
        "study": {"run_ref": "trial", "turn": {**opened["study"]["turn"], "state": "reserved"}}
    }

    def lose(*args: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(bridge, "host", lose)
    with pytest.raises(TimeoutError):
        bridge.bind_reservation(journal, "container", "project", opened, evidence)
    journal.db.close()
    journal = bridge.TrialJournal(tmp_path)
    assert (
        journal.last("preparation")["request_ref"] == "req" and journal.last("reservation") is None
    )
    with pytest.raises(RuntimeError, match="unowned"):
        bridge.bind_reservation(journal, "foreign", "project", committed, evidence)
    assert (
        bridge.bind_reservation(journal, "container", "project", committed, evidence) == committed
    )
    with pytest.raises(sqlite3.IntegrityError):
        bridge.bind_reservation(journal, "container", "project", committed, evidence)
    journal.db.close()


@pytest.mark.parametrize("expired_recovery", [False, True])
def test_reconcile_after_process_loss_before_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired_recovery: bool
) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_orca_c1")
    journal = bridge.TrialJournal(tmp_path)
    base = dict(
        state="reserved", request_sha256="1" * 64, coverage_ref="2" * 64, account_ref="fixture"
    )
    journal.fact("reservation", {"view": {"study": {"turn": base}}})
    journal.fact("launch_intent", {"terminal": "fixture-terminal"})
    journal.fact(
        "exec_receipt",
        {
            "exit_code": 0,
            "threads": ["original"],
            "events": ["thread.started", "turn.started", "turn.completed"],
            "usage": [{"input_tokens": 7, "output_tokens": 3}],
        },
    )
    if expired_recovery:
        journal.fact(
            "recovery", {**base, "receipt": {**base, "state": "send_unknown"}, "answer": None}
        )
    journal.db.close()
    journal = bridge.TrialJournal(tmp_path)

    def lookup(_: Path, ref: str) -> tuple[dict[str, Any], dict[str, Any], str]:
        assert ref == "original"
        return (
            {"id": ref, "model": "fixture"},
            {"id": "turn", "completedAt": datetime.now(UTC).timestamp()},
            "fixture answer",
        )

    monkeypatch.setattr(bridge, "completed_thread", lookup)
    monkeypatch.setattr(bridge, "account", lambda *_: {"has_credits": False})
    delivery = bridge.reconcile(tmp_path, journal)
    assert (
        delivery["receipt"]["state"] == "answered"
        and delivery["receipt"]["usage"]["input_tokens"] == 7
    )
    assert journal.db.execute("SELECT count(*) FROM dispatched").fetchone() == (0,)
    assert bridge.reconcile(tmp_path, journal) == delivery
    journal.db.close()
