"""A/B/C normal study hosts, real worker deliveries and authorized Studio projections."""

import hashlib
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

import psycopg
import pytest
from mypy_boto3_s3 import S3Client

from eureka import private_study_setup
from eureka.agenda import AgendaRequest, Replay
from eureka.agenda_counter import CONSTANT
from eureka.agenda_cycle import public_counter_replay
from eureka.agenda_host import AgendaHost
from eureka.arp_evidence import StaffCredential
from eureka.counter_experiment import CounterProgram
from eureka.dare.agenda_contracts import AgendaAnswer
from eureka.dare.arp_access import digest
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


@pytest.mark.parametrize(
    "case",
    [
        "support",
        "challenge",
        "one_budget",
        "revoked",
        "unknown",
        "changed_calibration",
        "deadline",
        "execution_failure",
        "swapped_receipts",
    ],
)
def test_cycles(
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    record_property: Callable[[str, object], None],
) -> None:
    monkeypatch.setattr(private_study_setup, "STUDY_STATE", tmp_path)
    monkeypatch.delenv("EUREKA_PRIVATE_PREVIEW", raising=False)
    with psycopg.connect(database) as db:
        lineage = db.execute("SELECT lineage FROM recovery_control").fetchall()[0][0]
        now = datetime.now(UTC)
        c = PrivateConfig.model_validate(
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
            previous_score=3 if case == "changed_calibration" else 2,
            current_score=6 if case == "changed_calibration" else 4,
            previous_config="synthetic",
            current_config="synthetic",
        )
        enrollment = {"changed_calibration": 3, "one_budget": 1}.get(case, 2)
        install_project(
            db,
            c,
            source_version(c),
            obs,
            300,
            False,
            False,
            mechanism=True,
            agenda_goal="Study the public counter.",
            agenda_rounds=enrollment,
        )
        install_agenda_code(db, c)
        if case == "deadline":
            # Give this disposable case a real, short deadline before the first host command.
            db.execute("UPDATE research_pack SET max_seconds=1 WHERE id=%s", (c.ref("study/pack"),))
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    cycles = AgendaCycles(database, store, c)
    agenda = AgendaHost(database, store)
    spec = AgendaRequest(goal=cycles.goal, sources=(cycles.source,))
    ctx = c.context("manager", "initial-public-replay")
    _, visible = agenda.freeze(ctx, spec)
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
    record_property("public_input_sha256", material.source.sha256)
    record_property("B0_candidate_attempts", len(baseline.attempts))
    assert baseline.candidate.predictions["anchor"] == material.observations.rows[0].value * 3
    replay = public_counter_replay(visible)
    assert replay
    candidates = AgendaAnswer.model_validate_json(replay.content).candidates
    primary, rival = candidates[0].hypotheses
    rival = rival.model_copy(
        update=dict(mechanism="Plateau at the largest observed total", scope=CONSTANT, prediction=4)
    )
    # Both hypotheses are drawn from the public observations. The actual counter produces
    # the primary forecast; the reversed order yields a measured counterexample.
    pairs = (primary, rival) if case in {"support", "changed_calibration"} else (rival, primary)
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
    record_property("root_selection", str(root))
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (0,)
    if case == "swapped_receipts":
        original = AgendaCounterStudy.run_selected

        def swapped(host: AgendaCounterStudy, selection: UUID) -> dict[str, Any]:
            out: dict[str, Any] = original(host, selection)
            refs = out["receipt_refs"]
            return {
                **out,
                "receipt_refs": {"primary": refs["replication"], "replication": refs["primary"]},
            }

        monkeypatch.setattr(AgendaCounterStudy, "run_selected", swapped)
        with pytest.raises(Rejected, match="counter_verified_receipts_required"):
            cycles.advance(root)
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT count(*) FROM research_version WHERE payload ? 'cycle'"
            ).fetchone() == (0,)
            assert db.execute(
                "SELECT count(*) FROM research_append WHERE operation='receipt'"
            ).fetchone() == (2,)
        return
    if case == "execution_failure":

        def failed(*args: Any) -> bytes:
            raise Rejected("counter_executor_unavailable")

        monkeypatch.setattr(CounterProgram, "execute", failed)
        incomplete = cycles.advance(root)
        assert incomplete["reason"] == "incomplete_evidence"
        audit = incomplete["rounds"][0]
        assert (audit["planned_arms"], audit["received_arms"], audit["next_selection"]) == (
            300,
            0,
            None,
        )
        assert cycles.advance(root) == incomplete
        record_property("continuation", json.dumps(incomplete))
        return
    if case == "deadline":
        deadline, _ = cycles._root(root)
        with psycopg.connect(database) as db:
            db.execute("SELECT pg_sleep_until(%s)", (deadline,))
        assert cycles.advance(root)["reason"] == "cycle_deadline"
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM research_permit").fetchone() == (0,)
        return
    if case == "unknown":
        next_ctx = c.context("manager", "different-root")
        _, fresh = agenda.freeze(next_ctx, spec)
        changed = answer.model_copy(
            update=dict(
                request_ref=fresh.request_ref,
                context_sha256=fresh.digest,
                candidates=(
                    item.model_copy(
                        update=dict(
                            question="Could a different public contrast explain the response?"
                        )
                    ),
                    other,
                ),
            )
        )
        other_root = agenda.replay(
            next_ctx, spec, Replay(format="synthetic_json", content=changed.model_dump_json())
        )

        def interrupted(*args: Any) -> bytes:
            raise ConnectionError("lost after reservation, before receipt")

        monkeypatch.setattr(CounterProgram, "execute", interrupted)
        with pytest.raises(ConnectionError, match="lost after"):
            cycles.advance(root)

        def exposure() -> list[tuple[Any, ...]]:
            with psycopg.connect(database) as db:
                return db.execute("""SELECT i.run_id,a.unit_ref,r.unknown_held FROM counter_invocation i
                  JOIN reservation r USING(project_id,run_id) JOIN budget_account a ON
                  (a.project_id,a.id)=(r.project_id,r.account_id) WHERE a.kind='resource'
                  ORDER BY i.run_id,a.unit_ref""").fetchall()

        initial = exposure()
        assert [(row[1], row[2]) for row in initial] == [("action", 150), ("world_tick", 4800)]
        record_property("unknown_original_run", str(initial[0][0]))
        record_property("unknown_held", json.dumps({row[1]: int(row[2]) for row in initial}))
        for _ in range(2):
            waiting = cycles.advance(root)
            assert waiting["pending"]["reason"] == "counter_invocation_pending"
            assert exposure() == initial
        with pytest.raises(Rejected, match="command_conflict"):
            cycles.advance(other_root)
        assert exposure() == initial
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (1,)
            assert db.execute("SELECT sum(unknown_held) FROM budget_account").fetchall()[0][0] > 0
        return
    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(lambda _: cycles.advance(root), range(2)))
    first = next(r for r in attempts if r["reason"] != "already_running")
    assert first["reason"] == "awaiting_validation_events", first
    assert first["rounds"][0]["received_arms"] == 300
    worker = EventWorker(database)

    def deliver() -> None:
        for _ in range(1000):
            if not worker.step():
                return
        pytest.fail("worker did not drain")

    deliver()
    if case == "revoked":
        manifest = UUID(first["rounds"][0]["manifest_ref"])
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s",
                (uuid5(manifest, "counter-reviewer/None"),),
            )
        denied = cycles.advance(root)
        assert denied.get("reason", denied.get("pending", {}).get("reason")) == "forbidden", denied
        with psycopg.connect(database) as db:
            assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (2,)
        return
    second = cycles.advance(root)
    if case in {"challenge", "changed_calibration"}:
        assert (
            second.get("reason") == "awaiting_validation_events" and len(second["rounds"]) == 2
        ), second.get("pending", second)
        deliver()
    if case == "changed_calibration":
        third = cycles.advance(root)
        assert len(third["rounds"]) == 3 and third["reason"] == "awaiting_validation_events", third
        deliver()
    final = AgendaCycles(database, store, c).advance(root)
    record_property("continuation", json.dumps(final))
    assert final == cycles.advance(root)
    count = 3 if case == "changed_calibration" else 2 if case == "challenge" else 1
    assert len(final["rounds"]) == count
    assert (
        final["reason"]
        == {
            "one_budget": "no_eligible_direction",
            "support": "supported_in_frozen_scope",
            "challenge": "independent_verification_inconclusive",
            "changed_calibration": "independent_verification_inconclusive",
        }[case]
    )
    if case != "support":
        assert final["rounds"][0]["verdict"] == "challenge"
        assert final["rounds"][0]["next_selection"]
    if count == 2:
        assert final["rounds"][1]["selection_ref"] == final["rounds"][0]["next_selection"]
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM counter_invocation").fetchone() == (2 * count,)
        assert db.execute("SELECT sum(calls),sum(visits) FROM counter_measurement").fetchone() == (
            300 * count,
            9750 * count,
        )

    def read_studio(who: CommandContext) -> tuple[dict[str, Any], dict[str, Any]]:
        token = uuid4().hex
        credential = StaffCredential(
            who, digest(token), frozenset({Scope.RESEARCH_READ}), c.expires
        )
        reads = ResearchReads(database, ctx.project, uuid4().hex, (credential,))
        records: dict[str, Any] = {}
        receipts: dict[str, Any] = {}
        cursor = ""
        while True:
            page = reads.research_foundation(token, cursor, cycles.goal)
            records.update((r["version_ref"], r) for r in page["records"])
            receipts.update((r["receipt_ref"], r) for r in page["receipts"])
            cursor = page["next_cursor"]
            if not cursor:
                return records, receipts

    staff_records, _ = read_studio(c.context("staff"))
    for r in final["rounds"]:
        manifest = UUID(r["manifest_ref"])
        viewer = replace(
            c.context("counter-reviewer"), grant=uuid5(manifest, "counter-reviewer/None")
        )
        records, receipts = read_studio(viewer)
        with psycopg.connect(database) as db:
            rec = records[r["decision_version_ref"]]
            assert rec["payload"]["cycle"]["receipts"] == r["receipts"]
            assert rec["payload"]["cycle"]["next_selection"] == r["next_selection"]
            assert r["decision_version_ref"] not in staff_records
            for receipt in r["receipts"].values():
                row = receipts[receipt]
                artifact = row["payload"]["counter_result"]["artifact_ref"]
                version, sha, size = db.execute(
                    "SELECT object_version,sha256,byte_length FROM artifact_version WHERE id=%s",
                    (artifact,),
                ).fetchall()[0]
                with objects[0].get_object(
                    Bucket=MATERIALS, Key=f"{ctx.project}/{artifact}", VersionId=version
                )["Body"] as body:
                    data = body.read()
                assert (hashlib.sha256(data).hexdigest(), len(data)) == (sha, size)
