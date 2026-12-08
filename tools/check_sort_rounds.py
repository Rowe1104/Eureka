"""Reconcile two completed host turns with native transcripts and physical program provenance.

Partial/unknown runs keep their original records; this checker only verifies a completed chain.
Run as a module from the checkout with src on PYTHONPATH. Inputs stay on the auditing host.
"""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from eureka.dare.bounded_contracts import Proposal, Reading
from eureka.research_sdk.bounded_sort import ordered_ranks

from .check_sort_native_turn import NativeTurn, read_native, sha256
from .check_sort_owner_source import STUDY_ID


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def ranks(reading: Reading) -> tuple[int, ...]:
    return ordered_ranks(reading.trial.length, reading.trial.order)


def one_event(rows: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    found = [row for row in rows if row["study"]["detail"]["event"] == kind]
    require(len(found) == 1, f"expected one {kind}")
    return found[0]


def check_journal(path: Path, number: int, native: NativeTurn, request_ref: str) -> dict[str, Any]:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        authority = f"WP04-132-{STUDY_ID}/{number}"
        require(
            conn.execute("SELECT authority,request FROM trial").fetchall()
            == [(authority, native.evidence["request_sha256"])],
            "wrong journal reservation",
        )
        require(
            conn.execute("SELECT authority FROM dispatched").fetchall() == [(authority,)],
            "wrong journal dispatch",
        )
        data = conn.execute("SELECT kind,data FROM facts ORDER BY sequence").fetchall()

    def fact(kind: str) -> dict[str, Any]:
        found = [json.loads(raw) for name, raw in data if name == kind]
        require(len(found) == 1, f"expected one journal {kind}")
        return dict(found[0])

    reserved = fact("reservation")["view"]
    launch = fact("launch_intent")
    exit_fact = fact("native_exit")
    require(
        reserved["prompt"] == native.request
        and reserved["study"]["turn"]["request_ref"] == request_ref,
        "journal prompt or key mismatch",
    )
    native_stdout = [json.loads(line) for line in exit_fact["stdout"].splitlines()]
    require(
        exit_fact["code"] == 0
        and [row["thread_id"] for row in native_stdout if row["type"] == "thread.started"]
        == [native.evidence["thread"]],
        "native process did not finish this thread",
    )
    require(
        sum(row["type"] == "turn.started" for row in native_stdout) == 1, "ambiguous native starts"
    )
    usage = [row["usage"] for row in native_stdout if row["type"] == "turn.completed"]
    require(len(usage) == 1, "incomplete native stdout receipt")
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
        require(usage[0][key] == native.evidence["native_turn_token_usage"][key], "token mismatch")
    return {"launch": launch, "reserved_version": reserved["version_ref"]}


def reconcile(
    pg: dict[str, Any],
    studio: dict[str, Any],
    native: list[NativeTurn],
    launches: list[dict[str, Any]],
    program_bytes: bytes,
) -> dict[str, Any]:
    require(len(native) == len(launches) == 2, "two independent native turns required")
    require(
        len({turn.evidence["thread"] for turn in native}) == 2
        and len({turn.evidence["turn"] for turn in native}) == 2,
        "reused native turn or thread",
    )
    for key in ("candidate", "project", "goal", "run_ref"):
        require(pg[key] == studio[key], "snapshot binding mismatch")
    require(pg["run_ref"] == STUDY_ID, "wrong study")
    rows = pg["records"]
    version_refs = [row["ref"] for row in rows]
    require(
        bool(rows) and len(version_refs) == len(set(version_refs)), "missing or duplicate history"
    )
    require(
        [{"ref": row["ref"], "study": row["study"]} for row in rows] == studio["records"],
        "independent Studio projection mismatch",
    )
    source = pg["source"]
    require(sha256(program_bytes) == source["sha256"], "physical program content mismatch")
    perm = rows[0]["study"]["permission"]
    opened, deadline = (datetime.fromisoformat(perm[k]) for k in ("opened_at", "deadline"))
    require(
        perm["candidate"] == pg["candidate"]
        and perm["submission_limit"] == 2
        and perm["intervention_limit"] == 2
        and perm["time_limit_seconds"] == 1800
        and deadline == opened + timedelta(seconds=1800),
        "wrong shared resource window",
    )
    previous = pg["baseline_ref"]
    last_at = opened
    for row in rows:
        study = row["study"]
        at = datetime.fromisoformat(row["at"])
        require(
            study["schema_version"] == "bounded-study@3"
            and study["run_ref"] == STUDY_ID
            and study["permission"] == perm
            and study["previous_version_ref"] == previous
            and last_at <= at < deadline,
            "broken history or expired effect",
        )
        previous, last_at = row["ref"], at
    stages = [row["study"]["round_number"] for row in rows]
    require(set(stages) == {1, 2} and stages == sorted(stages), "interleaved or missing turns")
    initial = rows[0]["study"]["detail"]
    require(
        initial["event"] == "observed" and rows[0]["study"]["turn"]["state"] == "not_submitted",
        "missing initial readings",
    )
    known = {ranks(Reading.model_validate(r)) for r in initial["observations"]}
    source_result: dict[str, Any] | None = None
    prior_proposal: dict[str, Any] | None = None
    outcomes = []
    for number, (turn, attempt) in enumerate(zip(native, launches, strict=True), 1):
        branch = [row for row in rows if row["study"]["round_number"] == number]
        counts = Counter(row["study"]["detail"]["event"] for row in branch)
        require(
            counts["observed"] == (2 if number == 1 else 1)
            and all(counts[kind] == 1 for kind in ("proposed", "measurement_reserved", "judged"))
            and not set(counts).difference(
                {"observed", "proposed", "measurement_reserved", "judged", "orca_turn", "waiting"}
            ),
            "unexpected intervention, measurement or disposition in full history",
        )
        effects = [row for row in branch if row["study"]["turn"]["state"] == "answered"]
        plan = one_event(effects, "proposed")
        intent = one_event(effects, "measurement_reserved")
        measured = one_event(effects, "observed")
        judged = one_event(effects, "judged")
        require(
            intent["study"]["detail"]["frozen_version"] == plan["ref"]
            and intent["study"]["previous_version_ref"] == plan["ref"]
            and measured["study"]["previous_version_ref"] == intent["ref"]
            and judged["study"]["previous_version_ref"] == measured["ref"]
            and len({plan["transaction"], intent["transaction"], measured["transaction"]}) == 3,
            "measurement lacked separately committed freeze and intent",
        )
        reservations = [r for r in branch if r["study"]["turn"]["state"] == "reserved"]
        require(
            len(reservations) == 1 and reservations[0]["ref"] == attempt["reserved_version"],
            "ambiguous or missing committed reservation",
        )
        launch = attempt["launch"]
        turn_id = str(uuid5(UUID(STUDY_ID), f"submission-{number}"))
        require(
            all(
                r["study"]["turn"]["request_ref"] == turn_id
                and r["study"]["turn"]["request_sha256"] == turn.evidence["request_sha256"]
                and r["study"]["prior_result"] == source_result
                for r in branch
            ),
            "unstable turn source",
        )
        receipt = plan["study"]["turn"]
        require(
            receipt["thread_ref"] == turn.evidence["thread"]
            and receipt["turn_ref"] == turn.evidence["turn"]
            and receipt["actual_model"] == turn.evidence["model"] == "gpt-6.2-astra"
            and receipt["orca_terminal_ref"] == launch["terminal"]
            and receipt["response_sha256"] == turn.evidence["response_sha256"]
            and receipt["confirmed_submissions"] == receipt["slots_consumed"] == 1
            and receipt["usage"]["incremental_cost"] == 0,
            "product receipt mismatch",
        )
        require(
            all(row["study"]["turn"] == receipt for row in effects[effects.index(plan) :]),
            "answered receipt changed during the completed experiment",
        )
        require(
            datetime.fromisoformat(reservations[0]["at"])
            <= datetime.fromisoformat(launch["at"])
            <= datetime.fromisoformat(turn.evidence["started_at"])
            <= datetime.fromisoformat(turn.evidence["ended_at"])
            <= datetime.fromisoformat(plan["at"]),
            "submission, answer or freeze chronology mismatch",
        )
        for key in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "reasoning_output_tokens",
        ):
            require(
                receipt["usage"][key] == turn.evidence["native_turn_token_usage"][key],
                "PG usage mismatch",
            )
        answer = json.loads(turn.answer)
        facts = {"goal": pg["goal_text"], "observations": initial["observations"]}
        marker = "\nGoal and measurements:\n"
        if source_result is not None:
            marker = "\nResearch data:\n"
            facts = {
                "goal": pg["goal_text"],
                "initial_readings": initial["observations"],
                "prior_proposal": prior_proposal,
                "actual": source_result["actual"],
                "measured_version": source_result["measured_version"],
                "frozen_version": source_result["frozen_version"],
                "program_object_version": source_result["object_version"],
                "program_artifact": source_result["artifact"],
                "program_sha256": source_result["source_sha256"],
            }
            require(
                answer.pop("measured_version") == source_result["measured_version"]
                and answer.pop("observed_comparisons") == source_result["actual"]["comparisons"]
                and answer.pop("rationale").strip() == plan["study"]["rationale"]
                and bool(plan["study"]["rationale"]),
                "answer did not cite the preceding result",
            )
        prompt_parts = turn.request.split(marker)
        require(
            len(prompt_parts) == 2 and json.loads(prompt_parts[1]) == facts,
            "wrong native research context",
        )
        proposal = Proposal.model_validate(answer)
        prior_proposal = proposal.model_dump(mode="json")
        require(
            prior_proposal == plan["study"]["detail"]["proposal"],
            "answer differs from committed proposal",
        )
        samples = measured["study"]["detail"]["observations"]
        require(len(samples) == 1, "expected one measurement")
        reading = Reading.model_validate(samples[0])
        require(
            reading.trial == proposal.trial and ranks(reading) not in known,
            "non-new or unproposed condition",
        )
        known.add(ranks(reading))
        verdict = "neither"
        if proposal.predicted == reading.comparisons:
            verdict = "primary_only"
        elif proposal.rival_predicted == reading.comparisons:
            verdict = "rival_only"
        require(
            judged["study"]["detail"]["judgment"]
            == {"proposal": prior_proposal, "actual": samples[0], "verdict": verdict},
            "judgment mismatch",
        )
        source_result = {
            "measured_version": measured["ref"],
            "frozen_version": plan["ref"],
            "artifact": source["id"],
            "object_version": source["version"],
            "source_sha256": source["sha256"],
            "actual": samples[0],
        }
        outcomes.append(verdict)
    last = rows[-1]["study"]["detail"]
    require(
        last["event"] == "waiting" and last["reason"] == "two_round_budget_exhausted",
        "missing terminal disposition",
    )
    return {"matched_native_submissions": 2, "matched_new_measurements": 2, "verdicts": outcomes}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("postgres", "studio", "program", "workspace", "journal_root"):
        parser.add_argument(name, type=Path)
    parser.add_argument("rollouts", nargs=2, type=Path)
    args = parser.parse_args()
    pg, studio = (json.loads(p.read_bytes()) for p in (args.postgres, args.studio))
    turns, launches = [], []
    for number, path in enumerate(args.rollouts, 1):
        plans = [row for row in pg["records"] if row["study"]["round_number"] == number]
        receipt = one_event(plans, "proposed")["study"]["turn"]
        turn = read_native(
            path.read_bytes(),
            UUID(receipt["thread_ref"]),
            UUID(receipt["turn_ref"]),
            args.workspace,
        )
        turns.append(turn)
        launches.append(
            check_journal(
                args.journal_root / f"slot-{number}" / "journal.sqlite3",
                number,
                turn,
                receipt["request_ref"],
            )
        )
    print(json.dumps(reconcile(pg, studio, turns, launches, args.program.read_bytes())))


if __name__ == "__main__":
    main()
