"""Exercise the real agenda selection, approved counter methods, PG permits, S3 and EVP."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client

from eureka import private_study_setup
from eureka.agenda import AgendaRequest, Replay
from eureka.agenda_counter import CONSTANT, DISCRIMINATOR, PROPORTIONAL
from eureka.agenda_host import AgendaHost
from eureka.counter_experiment import CounterProgram
from eureka.dare.agenda_contracts import AgendaAnswer, Direction, Explanation
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.execution import Attempt
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_budget import PostgresBudget
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_agenda_counter import AgendaCounterStudy
from eureka.private_bootstrap import install_project, source_version
from eureka.private_config import PrivateConfig
from eureka.private_foundation_assets import install_agenda_code
from eureka.private_study_setup import StudyInput


def _interrupted_invocation(
    database: str,
    host: AgendaCounterStudy,
    selection: UUID,
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = host.config
    calls = 0

    def lost_receipt(*args: object) -> bytes:
        nonlocal calls
        calls += 1
        raise ConnectionError("lost after invocation admission")

    monkeypatch.setattr(CounterProgram, "execute", lost_receipt)
    if scenario == "unregistered_shortfall":
        original = host.execution.panel
        effect = uuid4()

        def hold_then_admit(
            ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt, *args: Any
        ) -> bytes:
            PostgresBudget(database).hold_effect(
                replace(ctx, command_id=effect),
                attempt.run,
                config.ref("study/budget/action"),
                effect,
                1,
            )
            return original(ctx, workflow, task, attempt, *args)

        monkeypatch.setattr(host.execution, "panel", hold_then_admit)
        waiting = host.run_selected(selection)
        assert (
            waiting["reason"] == "counter_budget_required"
            and host.run_selected(selection) == waiting
        )
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (0,)
            assert db.execute(
                "SELECT sum(unknown_held),sum(spent) FROM budget_account"
            ).fetchone() == (1, 0)
        assert calls == 0
        return

    with pytest.raises(ConnectionError, match="lost after invocation"):
        host.run_selected(selection)
    with psycopg.connect(database) as db:
        (original_run,) = db.execute("SELECT run_id FROM counter_invocation").fetchall()[0]
    restarted = AgendaCounterStudy(database, host.store, config)
    if scenario == "unknown_prior_run":
        # Expire the first lease and let the real recovery and decision services claim its retry.
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE policy_version SET attempt_limit=2 WHERE project_id=%s",
                (config.ref("project"),),
            )
            db.execute(
                "UPDATE lease SET issued_at=clock_timestamp()-interval '2 minutes',expires_at=clock_timestamp()-interval '1 minute' WHERE closed_at IS NULL"
            )
        scanner = config.context("scanner")
        assert restarted.execution.recover_one(scanner)
        with psycopg.connect(database) as db:
            db.execute("UPDATE task SET retry_at=clock_timestamp() WHERE state='RETRY'")
        assert restarted.execution.recover_one(scanner)
        waiting = restarted.run_selected(selection)
        assert waiting["reason"] == "counter_unresolved_prior_run", waiting
    else:
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(restarted.run_selected, [selection, selection]))
        waiting = outcomes[0]
        assert waiting["reason"] == "counter_invocation_pending" and outcomes[1] == waiting
    assert waiting["wait_version_ref"] and restarted.run_selected(selection) == waiting
    with psycopg.connect(database) as db:
        assert db.execute("SELECT run_id FROM counter_invocation").fetchall() == [(original_run,)]
        assert db.execute("SELECT count(*) FROM run").fetchone() == (
            2 if scenario == "unknown_prior_run" else 1,
        )
        assert db.execute("SELECT count(*) FROM counter_measurement").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM research_append WHERE operation='receipt'"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT unit_ref,unknown_held,spent FROM budget_account WHERE kind='resource' ORDER BY unit_ref"
        ).fetchall() == [
            ("action", 150, 0),
            ("actions", 0, 0),
            ("seconds", 0, 0),
            ("world_tick", 4800, 0),
        ]
        assert db.execute(
            "SELECT DISTINCT run_id FROM budget_ledger WHERE kind='unknown'"
        ).fetchall() == [(original_run,)]
        db.execute(
            "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s",
            (config.ref("manager/grant"),),
        )
    assert restarted.run_selected(selection)["reason"] == "forbidden"
    assert calls == 1


@pytest.mark.parametrize(
    "scenario",
    [
        "verified",
        "rival_selected",
        "missing_material",
        "revoked_at_execution",
        "method_revised",
        "budget_reduced",
        "executor_failure",
        "unknown_replay",
        "unknown_prior_run",
        "unregistered_shortfall",
    ],
)
def test_agenda_counter(
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
    monkeypatch.delenv("EUREKA_PRIVATE_PREVIEW", raising=False)
    now = datetime.now(UTC)
    with psycopg.connect(database) as db:
        (lineage,) = db.execute("SELECT lineage FROM recovery_control").fetchall()[0]
        config = PrivateConfig.model_validate(
            dict(
                version=1,
                lineage=lineage,
                created=now,
                expires=now + timedelta(hours=1),
                **{
                    k: uuid4().hex
                    for k in (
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
        obs = StudyInput(
            previous=1,
            current=2,
            previous_score=2,
            current_score=4,
            previous_config="synthetic",
            current_config="synthetic",
        )
        install_project(
            db,
            config,
            source_version(config),
            obs,
            300,
            False,
            False,
            mechanism=True,
            agenda_goal="Study the behavior of the public counter.",
        )
        install_agenda_code(db, config)
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    agenda = AgendaHost(database, store)
    host = AgendaCounterStudy(database, store, config)
    spec = AgendaRequest(goal=host.goal, sources=(host.source,))
    primary = config.ref("study/method/counter_panel")
    proposal = Direction(
        question="Does the increase in the public observations extend to larger inputs?",
        why_now="The observed length doubled",
        novelty_or_gap="The larger lengths were unmeasured",
        source_refs=(host.source,),
        required_method=primary,
        resource_estimate={"action": 300, "world_tick": 9750},
        hypotheses=(
            Explanation(
                mechanism="Proportional gain",
                prediction=6,
                falsifier="Gain stops increasing",
                scope=PROPORTIONAL,
                uncertainty="Two lengths observed",
            ),
            Explanation(
                mechanism="Plateau beyond the observed range",
                prediction=4,
                falsifier="Larger totals",
                scope=CONSTANT,
                uncertainty="Change point unknown",
            ),
        ),
        experiment=DISCRIMINATOR,
        next_action="Compare independent estimates",
    )

    def select(item: Direction) -> tuple[UUID, UUID]:
        ctx = config.context("manager", str(uuid4()))
        initial, visible = agenda.freeze(ctx, spec)
        assert visible.approved_methods[primary] == "counter_panel"
        other = item.model_copy(
            update={
                "question": "What if an uninstalled sensor were available?",
                "required_method": uuid4(),
            }
        )
        answer = AgendaAnswer(
            request_ref=visible.request_ref, context_sha256=visible.digest, candidates=(other, item)
        )
        final = agenda.replay(
            ctx, spec, Replay(format="synthetic_json", content=answer.model_dump_json())
        )
        assert agenda.selected(ctx, host.goal, final).proposal == item
        return initial, final

    pending, selected = select(proposal)
    if scenario in {"unknown_replay", "unknown_prior_run", "unregistered_shortfall"}:
        _interrupted_invocation(database, host, selected, scenario, monkeypatch)
        return
    if scenario == "budget_reduced":
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE budget_account SET limit_units=149 WHERE id=%s",
                (config.ref("study/budget/action"),),
            )
        result = host.run_selected(selected)
        assert result["reason"] == "counter_waiting_for_permit" and result["wait_version_ref"]
        assert host.run_selected(selected) == result
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
        return
    if scenario == "executor_failure":

        def unavailable(*args: Any) -> bytes:
            raise Rejected("counter_executor_unavailable")

        monkeypatch.setattr(CounterProgram, "execute", unavailable)
        result = host.run_selected(selected)
        assert result["status"] == "incomplete" and result["verdict"] == "inconclusive"
        assert host.run_selected(selected) == result
        return
    if scenario == "missing_material":
        with psycopg.connect(database) as db:
            ref, version = db.execute(
                """SELECT a.id,a.object_version FROM artifact_version a JOIN material_schema s
                ON (s.project_id,s.id)=(a.project_id,a.schema_id) WHERE a.project_id=%s AND s.kind='task_artifact'""",
                (config.ref("project"),),
            ).fetchall()[0]
        objects[0].delete_object(
            Bucket=MATERIALS, Key=f"{config.ref('project')}/{ref}", VersionId=version
        )
        result = host.run_selected(selected)
        assert result["reason"] == "object_not_ready" and result["wait_version_ref"]
        assert host.run_selected(selected) == result
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
        return
    if scenario == "method_revised":
        admitted = host._admit(selected)
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE research_template SET max_seconds=max_seconds+1 WHERE (project_id,method_id)=(%s,%s)",
                (config.ref("project"), primary),
            )
        result = host.run_selected(selected)
        assert result["reason"] == "counter_freeze_mismatch" and result["wait_version_ref"]
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT version_ref FROM research_version WHERE kind='experiment_plan'"
            ).fetchall() == [(admitted[3],)]
            assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
        return
    if scenario == "revoked_at_execution":
        execute = host.execution.panel

        def revoke_then_execute(*args: Any, **kwargs: Any) -> bytes:
            with psycopg.connect(database) as db:
                assert db.execute(
                    "SELECT count(*) FROM research_permit WHERE state='CONSUMED'"
                ).fetchone() == (1,)
                db.execute(
                    "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s",
                    (config.ref("manager/grant"),),
                )
            return execute(*args, **kwargs)

        monkeypatch.setattr(host.execution, "panel", revoke_then_execute)
        assert host.run_selected(selected)["reason"] == "forbidden"
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM research_append").fetchone() == (0,)
        return
    _, revised = select(
        proposal.model_copy(
            update={
                "question": "Is a constant response plausible beyond the observed range?",
                "hypotheses": tuple(reversed(proposal.hypotheses)),
            }
        )
    )
    if scenario == "rival_selected":
        finished = host.run_selected(revised)
        assert finished["status"] == "verified" and finished["verdict"] == "challenge"
        assert finished["selection_version_ref"] == str(revised)
        return
    for change, reason in (
        ({"required_method": config.ref("study/method/observe")}, "missing_method"),
        ({"resource_estimate": {"action": 1, "world_tick": 1}}, "missing_budget"),
        (
            {
                "experiment": DISCRIMINATOR.model_copy(
                    update={"stop_condition": "Stop after a favorable result"}
                )
            },
            "counter_experiment_unavailable",
        ),
    ):
        _, rejected = select(
            proposal.model_copy(
                update=change | {"question": "Can the behavior be tested with " + reason + "?"}
            )
        )
        wait = host.run_selected(rejected)
        assert wait["reason"] == reason and wait["wait_version_ref"] and wait["restart_condition"]
        assert host.run_selected(rejected) == wait
    assert host.run_selected(pending)["status"] == "waiting"
    prior = host._admit(revised)
    current = host._admit(selected)
    assert prior[3] != current[3] and prior[2].counter_panel and current[2].counter_panel
    assert prior[2].counter_panel.assignments[0].primary_prediction == 4
    assert current[2].counter_panel.assignments[0].primary_prediction == 6
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
    finished = host.run_selected(selected)
    assert finished["status"] == "verified" and finished["verdict"] == "support", finished
    assert finished["plan_ref"] == str(current[3]) and finished["context_ref"] == str(pending)
    assert AgendaCounterStudy(database, store, config).run_selected(selected) == finished
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM research_permit WHERE state='CONSUMED'"
        ).fetchone() == (2,)
        assert db.execute("SELECT sum(calls),sum(visits) FROM counter_measurement").fetchone() == (
            300,
            9750,
        )
        assert db.execute(
            "SELECT count(*) FROM research_append WHERE operation='receipt'"
        ).fetchone() == (2,)
        assert finished["receipt_refs"] == {
            cohort: str(ref)
            for cohort, ref in db.execute(
                "SELECT payload->'counter_result'->>'cohort',receipt_ref FROM research_append WHERE version_ref=%s AND operation='receipt'",
                (finished["manifest_ref"],),
            )
        }
        rows = db.execute(
            """SELECT a.id,a.object_version,a.sha256,a.byte_length FROM research_append r JOIN artifact_version a
            ON (a.project_id,a.id)=(r.project_id,(r.payload->'counter_result'->>'artifact_ref')::uuid)
            WHERE r.version_ref=%s""",
            (finished["manifest_ref"],),
        ).fetchall()
        assert len(rows) == 2
        for artifact, version, sha256, length in rows:
            with objects[0].get_object(
                Bucket=MATERIALS, Key=f"{config.ref('project')}/{artifact}", VersionId=version
            )["Body"] as body:
                raw = body.read()
            assert (hashlib.sha256(raw).hexdigest(), len(raw)) == (sha256, length)
        db.execute(
            "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s",
            (config.ref("researcher/grant"),),
        )
    assert host.run_selected(selected)["reason"] == "forbidden"
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (2,)
