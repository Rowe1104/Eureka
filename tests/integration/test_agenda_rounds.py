"""Check the bounded Development enrollment against PostgreSQL accounts and actual panel usage."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client

from eureka import private_bootstrap, private_study_setup
from eureka.agenda import AgendaRequest, Replay
from eureka.agenda_counter import CONSTANT, DISCRIMINATOR, PROPORTIONAL, TOTAL_RESOURCES
from eureka.agenda_host import AgendaHost
from eureka.dare.agenda_contracts import AgendaAnswer, Direction, Explanation
from eureka.dare.domain.authority import Rejected
from eureka.dare.materials import MaterialStore
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_agenda_counter import AgendaCounterStudy
from eureka.private_bootstrap import install_project, source_version
from eureka.private_config import PrivateConfig
from eureka.private_foundation_assets import install_agenda_code
from eureka.private_study_setup import StudyInput


@pytest.mark.parametrize("rounds", [1, 2, 3])
def test_frozen_rounds(
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rounds: int,
) -> None:
    monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
    monkeypatch.delenv("EUREKA_PRIVATE_PREVIEW", raising=False)
    mission = "Study changes in output of a local counter."
    obs = StudyInput(
        previous=1,
        current=2,
        previous_score=2,
        current_score=4,
        previous_config="test",
        current_config="test",
    )
    now = datetime.now(UTC)
    with psycopg.connect(database) as db:
        lineage = db.execute("SELECT lineage FROM recovery_control").fetchall()[0][0]
        config = PrivateConfig.model_validate(
            dict(
                version=1,
                lineage=lineage,
                created=now,
                expires=now + timedelta(hours=1),
                **{
                    name: uuid4().hex
                    for name in (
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
            agenda_rounds=rounds,
        )
        install_agenda_code(db, config)
        assert dict(
            db.execute(
                "SELECT unit_ref,limit_units FROM budget_account WHERE kind='resource' AND scope_ref=%s",
                (project,),
            ).fetchall()
        ) == {
            "actions": 1,
            "seconds": 50,
            "action": rounds * 300,
            "world_tick": 18601 + (rounds - 1) * 9750,
        }
        assert db.execute(
            "SELECT caps,derivation_limit FROM research_pack WHERE (project_id,id)=(%s,%s)",
            (project, config.ref("study/pack")),
        ).fetchone() == (TOTAL_RESOURCES, 1 + 2 * rounds)

    # This check reopens an installed project. The independent vault and local enrollment files
    # have their own integration suite; the policy digest and budgets here are real database rows.
    monkeypatch.setattr(private_bootstrap, "prepare", lambda *_: config)
    monkeypatch.setattr(private_bootstrap, "vault", lambda *_: None)
    assert private_bootstrap.bootstrap(obs, agenda_goal=mission, agenda_rounds=rounds) == project
    if rounds == 1:
        assert private_bootstrap.bootstrap(obs, agenda_goal=mission) == project
    with pytest.raises(Rejected, match="study_bootstrap_conflict"):
        private_bootstrap.bootstrap(obs, agenda_goal=mission, agenda_rounds=1 if rounds != 1 else 2)
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    engine = AgendaHost(database, store)
    counter = AgendaCounterStudy(database, store, config)
    spec = AgendaRequest(goal=counter.goal, sources=(counter.source,))
    for i in range(rounds + 1):
        ctx = replace(config.context("manager"), command_id=uuid4())
        _, visible = engine.freeze(ctx, spec)
        item = Direction(
            question=f"Does model {i + 1} describe the counter?",
            why_now="Public timings",
            novelty_or_gap="New predicted response",
            source_refs=spec.sources,
            required_method=config.ref("study/method/counter_panel"),
            hypotheses=(
                Explanation(
                    mechanism="Proportional",
                    prediction=3 * (i + 1),
                    falsifier="A plateau",
                    scope=PROPORTIONAL,
                    uncertainty="Few sizes",
                ),
                Explanation(
                    mechanism="Constant",
                    prediction=2,
                    falsifier="A changing total",
                    scope=CONSTANT,
                    uncertainty="Few sizes",
                ),
            ),
            experiment=DISCRIMINATOR,
            resource_estimate=TOTAL_RESOURCES,
            next_action="Compare predictions",
        )
        other = item.model_copy(
            update={"question": "Unavailable sensor", "required_method": uuid4()}
        )
        replay = Replay(
            format="synthetic_json",
            content=AgendaAnswer(
                request_ref=visible.request_ref,
                context_sha256=visible.digest,
                candidates=(item, other),
            ).model_dump_json(),
        )
        selected = engine.replay(ctx, spec, replay)
        assert engine.replay(ctx, spec, replay) == selected
        if i == rounds:
            with pytest.raises(Rejected, match="selection_unavailable"):
                engine.selected(ctx, counter.goal, selected)
            break
        result = counter.run_selected(selected)
        assert result["status"] == "verified", result
        assert counter.run_selected(selected) == result
    with psycopg.connect(database) as db:
        assert db.execute("SELECT sum(calls),sum(visits) FROM counter_measurement").fetchone() == (
            300 * rounds,
            9750 * rounds,
        )
        assert db.execute(
            "SELECT count(*) FROM research_permit WHERE state='CONSUMED'"
        ).fetchone() == (2 * rounds,)
