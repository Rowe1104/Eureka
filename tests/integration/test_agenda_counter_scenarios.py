"""Real-DB development scenarios for confounding, null effect and in-run distribution shift."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

import psycopg
import pytest
from mypy_boto3_s3 import S3Client

from eureka import private_bootstrap, private_study_setup
from eureka.agenda import AgendaRequest, Replay
from eureka.agenda_counter import CONSTANT, PROPORTIONAL
from eureka.agenda_cycle import public_counter_replay
from eureka.agenda_host import AgendaHost
from eureka.arp_evidence import StaffCredential
from eureka.dare.agenda_contracts import AgendaAnswer
from eureka.dare.arp_access import digest
from eureka.dare.counter_contracts import CounterEnvironment, CounterRegime
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_events import EventWorker
from eureka.hypothesis_engine import Condition, DiscoveryInput, discover
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_agenda_counter import AgendaCounterStudy
from eureka.private_agenda_cycles import AgendaCycles
from eureka.private_bootstrap import install_project, source_version
from eureka.private_config import PrivateConfig
from eureka.private_foundation_assets import install_agenda_code
from eureka.private_study_setup import StudyInput
from eureka.research_reads import ResearchReads


def _config(lineage: UUID) -> PrivateConfig:
    now = datetime.now(UTC)
    return PrivateConfig.model_validate(
        dict(
            version=1,
            lineage=lineage,
            created=now,
            expires=now + timedelta(hours=1),
            **{
                key: uuid4().hex
                for key in (
                    "api_password",
                    "vault_password",
                    "vault_key",
                    "arp_key",
                    "evidence_key",
                    "owner_token",
                    "staff_token",
                    "browser_code",
                )
            },
        )
    )


def _read_studio(
    database: str, config: PrivateConfig, goal: UUID, who: CommandContext
) -> tuple[dict[str, Any], dict[str, Any]]:
    token = uuid4().hex
    credential = StaffCredential(
        who, digest(token), frozenset({Scope.RESEARCH_READ}), config.expires
    )
    reads = ResearchReads(database, who.project, uuid4().hex, (credential,))
    records: dict[str, Any] = {}
    receipts: dict[str, Any] = {}
    cursor = ""
    while True:
        page = reads.research_foundation(token, cursor, goal)
        records.update((row["version_ref"], row) for row in page["records"])
        receipts.update((row["receipt_ref"], row) for row in page["receipts"])
        cursor = page["next_cursor"]
        if not cursor:
            return records, receipts


SCENARIOS: dict[str, tuple[StudyInput, CounterEnvironment, int]] = {
    "confound_sham": (
        StudyInput(
            previous=1,
            current=2,
            previous_score=2,
            current_score=4,
            previous_config="synthetic",
            current_config="synthetic",
        ),
        CounterEnvironment(initial=CounterRegime(gain=2, confound="sham_leak")),
        2,
    ),
    "confound_work": (
        StudyInput(
            previous=1,
            current=2,
            previous_score=2,
            current_score=4,
            previous_config="synthetic",
            current_config="synthetic",
        ),
        CounterEnvironment(initial=CounterRegime(gain=2, confound="removed_short_circuit")),
        2,
    ),
    "null_effect": (
        StudyInput(
            previous=1,
            current=2,
            previous_score=0,
            current_score=0,
            previous_config="synthetic",
            current_config="synthetic",
        ),
        CounterEnvironment(initial=CounterRegime(gain=0, confound="none")),
        3,
    ),
    "in_run_shift_rounds": (
        StudyInput(
            previous=1,
            current=2,
            previous_score=2,
            current_score=4,
            previous_config="synthetic",
            current_config="synthetic",
        ),
        CounterEnvironment(
            initial=CounterRegime(gain=2),
            shifted=CounterRegime(gain=3),
            shift_after_invocations=2,
        ),
        3,
    ),
    "in_run_shift_replication": (
        StudyInput(
            previous=1,
            current=2,
            previous_score=2,
            current_score=4,
            previous_config="synthetic",
            current_config="synthetic",
        ),
        CounterEnvironment(
            initial=CounterRegime(gain=2),
            shifted=CounterRegime(gain=3),
            shift_after_invocations=1,
        ),
        2,
    ),
}


@pytest.mark.parametrize("case", list(SCENARIOS))
def test_counter_development_scenarios(
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    record_property: Callable[[str, object], None],
) -> None:
    monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
    monkeypatch.delenv("EUREKA_PRIVATE_PREVIEW", raising=False)
    obs, environment, enrollment = SCENARIOS[case]
    with psycopg.connect(database) as db:
        lineage = db.execute("SELECT lineage FROM recovery_control").fetchall()[0][0]
        config = _config(lineage)
        install_project(
            db,
            config,
            source_version(config),
            obs,
            300,
            False,
            False,
            mechanism=True,
            agenda_goal="Study the public counter.",
            agenda_rounds=enrollment,
            counter_environment=environment,
        )
        install_agenda_code(db, config)
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    cycles = AgendaCycles(database, store, config)
    agenda = AgendaHost(database, store)
    spec = AgendaRequest(goal=cycles.goal, sources=(cycles.source,))
    ctx = config.context("manager", "initial-public-replay")
    _, visible = agenda.freeze(ctx, spec)
    prompt = visible.prompt()
    for hidden_token in (
        "counter_environment",
        "sham_leak",
        "removed_short_circuit",
        "shift_after_invocations",
        "null_effect",
        "in_run_shift",
        "confound",
    ):
        assert hidden_token not in prompt
    material = visible.sources[0]
    baseline = discover(
        DiscoveryInput(
            observations=material.observations,
            goal_question=visible.mission,
            source_refs=(material.source,),
            conditions=(Condition(id="anchor", features={"input": 3}),),
        )
    )
    assert baseline.candidate and baseline.candidate.source_refs == (material.source,)
    assert baseline.candidate.predictions["anchor"] == material.observations.rows[0].value * 3
    replay = public_counter_replay(visible)
    assert replay is not None
    candidates = AgendaAnswer.model_validate_json(replay.content).candidates
    primary, rival = candidates[0].hypotheses
    if case == "null_effect":
        rival = rival.model_copy(
            update=dict(mechanism="Constant offset of one", scope=CONSTANT, prediction=1)
        )
        pairs = (primary, rival)
    else:
        rival = rival.model_copy(
            update=dict(
                mechanism="Plateau at the largest observed total", scope=CONSTANT, prediction=4
            )
        )
        pairs = (rival, primary) if case == "in_run_shift_rounds" else (primary, rival)
    item = candidates[0].model_copy(
        update=dict(question="What is the intact anchor at length three?", hypotheses=pairs)
    )
    other = candidates[1].model_copy(
        update=dict(
            question="Can the unavailable method explain the change?", required_method=uuid4()
        )
    )
    answer = AgendaAnswer(
        request_ref=visible.request_ref, context_sha256=visible.digest, candidates=(item, other)
    )
    root = agenda.replay(
        ctx, spec, Replay(format="synthetic_json", content=answer.model_dump_json())
    )
    worker = EventWorker(database)

    def deliver() -> None:
        for _ in range(1000):
            if not worker.step():
                return
        pytest.fail("worker did not drain")

    expected_rounds = 3 if case in {"null_effect", "in_run_shift_rounds"} else 1
    for step in range(expected_rounds):
        turn = cycles.advance(root)
        assert turn["reason"] == "awaiting_validation_events", turn
        assert len(turn["rounds"]) == step + 1
        assert turn["rounds"][-1]["received_arms"] == 300
        deliver()

    final = AgendaCycles(database, store, config).advance(root)
    assert final == cycles.advance(root)
    record_property("continuation", json.dumps(final))
    assert len(final["rounds"]) == expected_rounds

    expected_status = "stop" if expected_rounds == 3 else "wait"
    expected_reason = (
        "opportunity_limit" if expected_rounds == 3 else "independent_verification_inconclusive"
    )
    assert final["status"] == expected_status
    assert final["reason"] == expected_reason

    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (
            2 * expected_rounds,
        )
        assert db.execute(
            "SELECT count(*) FROM research_permit WHERE state='CONSUMED'"
        ).fetchone() == (2 * expected_rounds,)
        assert db.execute("SELECT count(*) FROM evidence_judgment").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM knowledge_revision").fetchone() == (0,)
        expected_visits = 7860 if case == "confound_work" else 9750 * expected_rounds
        assert db.execute("SELECT sum(calls),sum(visits) FROM counter_measurement").fetchone() == (
            300 * expected_rounds,
            expected_visits,
        )
        measurements = [
            (cohort, output)
            for cohort, output in db.execute(
                """SELECT m.cohort,m.output FROM counter_measurement m
                JOIN research_version rv ON (rv.project_id,rv.version_ref)=(m.project_id,m.manifest_ref)
                ORDER BY rv.recorded_at, CASE m.cohort WHEN 'primary' THEN 0 ELSE 1 END"""
            ).fetchall()
        ]
        receipt_rows = [
            (str(manifest), row)
            for manifest, row in db.execute(
                """SELECT version_ref,payload->'counter_result' FROM research_append
                WHERE operation='receipt' ORDER BY sequence"""
            ).fetchall()
        ]

    assert len(measurements) == 2 * expected_rounds
    assert len(receipt_rows) == 2 * expected_rounds
    assert all(r["verdict"] != "support" for r in final["rounds"])

    if case == "confound_sham":
        assert final["rounds"][0]["verdict"] == "inconclusive"
        assert final["rounds"][0]["next_selection"] is None
        primary_out, rep_out = measurements[0][1], measurements[1][1]
        assert primary_out["n3_intact"] == 6 and primary_out["n3_sham"] != 6
        assert primary_out["n3_sham_ticks"] == 3
        assert rep_out["n4_intact"] == 8 and rep_out["n4_sham"] != 8
        assert rep_out["n4_sham_ticks"] == 4
        for _, rec in receipt_rows:
            assert rec["verdict"] == "inconclusive"
            assert rec["reason"] == "missing_slots_or_control_mismatch"
            assert rec["effective_units"] == 30 and rec["effect"] == 1.0
    elif case == "confound_work":
        assert final["rounds"][0]["verdict"] == "inconclusive"
        assert final["rounds"][0]["next_selection"] is None
        primary_out, rep_out = measurements[0][1], measurements[1][1]
        assert primary_out["n3_removed"] == 0 and primary_out["n3_removed_ticks"] == 1
        assert primary_out["n3_intact_ticks"] == 3
        assert rep_out["n4_removed"] == 0 and rep_out["n4_removed_ticks"] == 1
        assert rep_out["n4_intact_ticks"] == 4
        for _, rec in receipt_rows:
            assert rec["verdict"] == "inconclusive"
            assert rec["reason"] == "missing_slots_or_control_mismatch"
            assert rec["effective_units"] == 0 and rec["effect"] is None and rec["interval"] is None
    elif case == "null_effect":
        assert [r["verdict"] for r in final["rounds"]] == ["challenge", "challenge", "challenge"]
        assert [r["action"] for r in final["rounds"]] == ["reselect", "reselect", "stop"]
        assert final["rounds"][1]["selection_ref"] == final["rounds"][0]["next_selection"]
        assert final["rounds"][2]["selection_ref"] == final["rounds"][1]["next_selection"]
        assert final["rounds"][2]["next_selection"] is None
        for _, output in measurements:
            assert all(v == 0 for k, v in output.items() if not k.endswith("_ticks"))
        for _, rec in receipt_rows:
            assert rec["verdict"] == "challenge"
            assert rec["reason"] == "preregistered_paired_interval"
            assert rec["effective_units"] == 30 and rec["effect"] == 0.0
            assert rec["interval"][1] < 0.5
    elif case == "in_run_shift_rounds":
        assert [r["verdict"] for r in final["rounds"]] == ["challenge", "challenge", "challenge"]
        assert [r["action"] for r in final["rounds"]] == ["reselect", "reselect", "stop"]
        assert final["rounds"][1]["selection_ref"] == final["rounds"][0]["next_selection"]
        assert final["rounds"][2]["selection_ref"] == final["rounds"][1]["next_selection"]
        assert final["rounds"][2]["next_selection"] is None
        # Round 1 ran under initial gain=2; Rounds 2 and 3 ran under shifted gain=3.
        assert measurements[0][1]["n3_intact"] == 6 and measurements[1][1]["n4_intact"] == 8
        assert measurements[2][1]["n3_intact"] == 9 and measurements[3][1]["n4_intact"] == 12
        assert measurements[4][1]["n3_intact"] == 9 and measurements[5][1]["n4_intact"] == 12
        for _, rec in receipt_rows:
            assert rec["verdict"] == "challenge"
            assert rec["effective_units"] == 30 and rec["effect"] == 0.0
    elif case == "in_run_shift_replication":
        assert final["rounds"][0]["verdict"] == "inconclusive"
        assert final["rounds"][0]["next_selection"] is None
        assert measurements[0][1]["n3_intact"] == 6
        assert measurements[1][1]["n4_intact"] == 12
        primary_rec, rep_rec = receipt_rows[0][1], receipt_rows[1][1]
        assert primary_rec["cohort"] == "primary" and primary_rec["verdict"] == "support"
        assert primary_rec["effect"] == 1.0 and primary_rec["effective_units"] == 30
        assert rep_rec["cohort"] == "replication" and rep_rec["verdict"] == "challenge"
        assert rep_rec["effect"] == 0.0 and rep_rec["effective_units"] == 30

    staff_records, _ = _read_studio(database, config, cycles.goal, config.context("staff"))
    for round_row in final["rounds"]:
        manifest = UUID(round_row["manifest_ref"])
        viewer = replace(
            config.context("counter-reviewer"), grant=uuid5(manifest, "counter-reviewer/None")
        )
        records, receipts = _read_studio(database, config, cycles.goal, viewer)
        assert round_row["decision_version_ref"] not in staff_records
        decision_rec = records[round_row["decision_version_ref"]]
        assert decision_rec["payload"]["cycle"]["receipts"] == round_row["receipts"]
        assert decision_rec["payload"]["cycle"]["next_selection"] == round_row["next_selection"]
        with psycopg.connect(database) as db:
            for receipt_ref in round_row["receipts"].values():
                artifact = receipts[receipt_ref]["payload"]["counter_result"]["artifact_ref"]
                version, sha, size = db.execute(
                    "SELECT object_version,sha256,byte_length FROM artifact_version WHERE id=%s",
                    (artifact,),
                ).fetchall()[0]
                with objects[0].get_object(
                    Bucket=MATERIALS, Key=f"{ctx.project}/{artifact}", VersionId=version
                )["Body"] as body:
                    data = body.read()
                assert (hashlib.sha256(data).hexdigest(), len(data)) == (sha, size)


def test_counter_environment_freeze_and_isolation(
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
    obs = StudyInput(
        previous=1,
        current=2,
        previous_score=2,
        current_score=4,
        previous_config="synthetic",
        current_config="synthetic",
    )
    non_default = CounterEnvironment(initial=CounterRegime(gain=0))
    mission = "Study the public counter."

    monkeypatch.setenv("EUREKA_PRIVATE_PREVIEW", "1")
    with pytest.raises(Rejected, match="invalid_counter_environment"):
        private_bootstrap.bootstrap(
            obs, agenda_goal=mission, agenda_rounds=1, counter_environment=non_default
        )
    monkeypatch.delenv("EUREKA_PRIVATE_PREVIEW", raising=False)
    with pytest.raises(Rejected, match="invalid_counter_environment"):
        private_bootstrap.bootstrap(obs, counter_environment=non_default)

    with psycopg.connect(database) as db:
        lineage = db.execute("SELECT lineage FROM recovery_control").fetchall()[0][0]
        config = _config(lineage)
        project = install_project(
            db,
            config,
            source_version(config),
            obs,
            300,
            False,
            False,
            mechanism=True,
            agenda_goal=mission,
            agenda_rounds=1,
            counter_environment=non_default,
        )
        install_agenda_code(db, config)

    monkeypatch.setattr(private_bootstrap, "prepare", lambda *_: config)
    monkeypatch.setattr(private_bootstrap, "vault", lambda *_: None)
    assert (
        private_bootstrap.bootstrap(
            obs, agenda_goal=mission, agenda_rounds=1, counter_environment=non_default
        )
        == project
    )
    with pytest.raises(Rejected, match="study_bootstrap_conflict"):
        private_bootstrap.bootstrap(obs, agenda_goal=mission, agenda_rounds=1)
    with pytest.raises(Rejected, match="study_bootstrap_conflict"):
        private_bootstrap.bootstrap(
            obs,
            agenda_goal=mission,
            agenda_rounds=1,
            counter_environment=CounterEnvironment(initial=CounterRegime(gain=3)),
        )

    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    agenda = AgendaHost(database, store)
    host = AgendaCounterStudy(database, store, config)
    spec = AgendaRequest(goal=host.goal, sources=(host.source,))
    ctx = config.context("manager", "tamper-check")
    _, visible = agenda.freeze(ctx, spec)
    replay = public_counter_replay(visible)
    assert replay is not None
    candidates = AgendaAnswer.model_validate_json(replay.content).candidates
    primary, rival = candidates[0].hypotheses
    assert primary.scope == PROPORTIONAL
    item = candidates[0].model_copy(
        update=dict(
            question="Does the frozen rate persist?",
            hypotheses=(
                primary,
                rival.model_copy(update=dict(scope=CONSTANT, prediction=4)),
            ),
        )
    )
    other = candidates[1].model_copy(
        update=dict(question="Unavailable sensor", required_method=uuid4())
    )
    selected = agenda.replay(
        ctx,
        spec,
        Replay(
            format="synthetic_json",
            content=AgendaAnswer(
                request_ref=visible.request_ref,
                context_sha256=visible.digest,
                candidates=(item, other),
            ).model_dump_json(),
        ),
    )
    host._admit(selected)
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE research_template
            SET requirements = jsonb_set(requirements, '{outcome_rules}', to_jsonb(%s::text))
            WHERE (project_id,task_type)=(%s,'counter_panel')""",
            (CounterEnvironment(initial=CounterRegime(gain=3)).to_ref(), project),
        )
    waiting = host.run_selected(selected)
    assert waiting["status"] == "waiting" and waiting["reason"] == "counter_method_version_mismatch"
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (0,)
