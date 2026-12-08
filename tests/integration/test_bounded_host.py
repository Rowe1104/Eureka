"""Normal goal bootstrap, durable call reservations and versioned results on PG/S3."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from mypy_boto3_s3 import S3Client
from sqlalchemy.exc import DBAPIError

from eureka.bounded_host import BoundedHost
from eureka.bounded_practice import PracticeHost
from eureka.dare.bounded_contracts import (
    Judged,
    ModelInput,
    ModelReply,
    Proposal,
    Trial,
    UsageReceipt,
    Waiting,
)
from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_events import EventWorker
from eureka.dare.practice_contracts import PracticeInput, Predictions
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.orca_study import BridgeEvidence, OrcaStudyHost, sha256_text
from eureka.private_bootstrap import install_project, source_version
from eureka.private_config import PrivateConfig
from eureka.research_reads import ResearchReads

from .test_events import drain
from .test_research_reads import credential


@pytest.mark.parametrize(
    "scenario",
    [
        "measured",
        "counterfactual",
        "revoked",
        "expired",
        "crash",
        "automatic",
        "automatic_counterfactual",
    ],
)
def test_two_round_committed_feedback(
    database: str,
    objects: tuple[S3Client, S3Client],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
) -> None:
    """Two independent engineering runs; only the first reading is perturbed in the second."""
    import importlib
    import json
    from argparse import Namespace

    from eureka.bounded_host import read_trial
    from eureka.dare.bounded_contracts import Proposed
    from eureka.dare.sort_approval import SortApproval
    from eureka.sort_study import Command, Operation, SortStudyHost

    title = "Study finite changes in local ordering work."
    config = enroll(database, title)
    goal, ctx = config.ref("goal"), config.context("manager")
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    host = SortStudyHost(database, store)
    counterfactual = scenario == "counterfactual"
    now = datetime.now(UTC)
    release = json.loads(Path("tools/examples/item132-c2-approval.example.json").read_bytes())
    release.update(
        decision="owner_c2_released",
        owner_event="engineering-owner-event",
        issued_at=now.isoformat(),
        start_by=(now + timedelta(minutes=2)).isoformat(),
        candidate="a" * 40,
        runtime_image="sha256:" + "c" * 64,
        client_sha256="d" * 64,
        goal_sha256=sha256_text(title),
        project=str(ctx.project),
        goal=str(goal),
        account_ref="offline",
    )
    raw = json.dumps(release)
    pin = sha256_text(raw)
    approval = SortApproval.verify(raw.encode(), pin, ctx.project, goal, "a" * 40)
    drain(EventWorker(database))
    if scenario.startswith("automatic"):
        monkeypatch.syspath_prepend(str(Path("tools").resolve()))
        bridge = importlib.import_module("run_sort_study")
        runner = bridge.Transport(
            tmp_path,
            Namespace(
                container="0" * 64,
                project=str(ctx.project),
                account="offline",
                approval_sha256=pin,
            ),
        )

        def local_command(
            op: Operation, version: str | None = None, evidence: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            cmd = Command.model_validate({"expected_version": version, "evidence": evidence})
            return host.command(ctx, goal, approval, pin, op, cmd).model_dump(mode="json")

        emitted: list[int] = []

        def offline_submit(view: dict[str, Any], journal: Any) -> None:
            study = view["study"]
            key = study["turn"]["request_sha256"]
            journal.send_once(key)
            n = study["round_number"]
            answer: dict[str, Any] = dict(
                question="How does measured work change?",
                explanation="Linear",
                rival="Quadratic",
                predicted=4,
                rival_predicted=10,
                falsifier="A nonlinear reading.",
            )
            length = 5
            if n == 2:
                facts = json.loads(view["prompt"].split("Research data:\n")[1])
                prior = facts["actual"]["comparisons"]
                length = 6 if prior == 10 else 7
                answer.update(
                    rationale=f"Previous measurement {prior} motivates this length.",
                    observed_comparisons=prior,
                    measured_version=facts["measured_version"],
                )
            emitted.append(length)
            answer["trial"] = {"length": length, "order": "descending"}
            raw_answer = json.dumps(answer)
            receipt = {
                **study["turn"],
                "state": "answered",
                "actual_model": approval.model,
                "ended_at": datetime.now(UTC).isoformat(),
                "confirmed_submissions": 1,
                "response_sha256": sha256_text(raw_answer),
                "thread_ref": f"offline-thread-{n}",
                "turn_ref": f"offline-turn-{n}",
                "orca_terminal_ref": "offline-only",
                "stop_outcome": "not_needed",
                "usage": {
                    **study["turn"]["usage"],
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "incremental_cost": 0,
                },
            }
            journal.fact(
                "delivery", {**runner.proof(view), "receipt": receipt, "answer": raw_answer}
            )

        if scenario == "automatic_counterfactual":

            def alternate(trial: Trial) -> Any:
                reading = read_trial(trial)
                return (
                    reading.model_copy(update={"comparisons": 11}) if trial.length == 5 else reading
                )

            monkeypatch.setattr("eureka.sort_study.read_trial", alternate)
        monkeypatch.setattr(runner, "host", local_command)
        monkeypatch.setattr(runner, "coverage", lambda: {"source": "engineering"})
        monkeypatch.setattr(runner, "submit", offline_submit)
        final = runner._drive()
        assert (
            final["detail"]["reason"] == "two_round_budget_exhausted" and runner._drive() == final
        )
        assert emitted == [5, 7 if scenario == "automatic_counterfactual" else 6]
        return
    view = host.command(ctx, goal, approval, pin, "open", Command())
    with pytest.raises(Rejected, match="binding_mismatch"):
        host.command(ctx, uuid4(), approval, pin, "open", Command())
    start = view.study.permission
    initial = view.version_ref
    measured: UUID | None = None
    frozen: UUID | None = None
    for n in (1, 2):
        proof = BridgeEvidence(
            request_sha256=sha256_text(view.prompt), account_ref="offline", coverage_ref="b" * 64
        )
        spec = Command(expected_version=view.version_ref, evidence=proof)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(host.command, ctx, goal, approval, pin, "reserve", spec)
                for _ in range(2)
            ]
        winners = [future.result() for future in futures if not future.exception()]
        assert len(winners) == 1 and sum(isinstance(f.exception(), Rejected) for f in futures) == 1
        reserved = winners[0]
        with pytest.raises(Rejected, match="version_changed"):
            host.command(ctx, goal, approval, pin, "reserve", spec)
        proposal = Proposal(
            question="How do counts change?",
            explanation="Linear",
            rival="Quadratic",
            trial=Trial(length=5, order="descending"),
            predicted=4,
            rival_predicted=10,
            falsifier="A nonlinear observation.",
        )
        answer = proposal.model_dump(mode="json")
        if n == 2:
            facts = json.loads(view.prompt.split("Research data:\n")[1])
            prior = facts["actual"]["comparisons"]
            assert prior == (11 if counterfactual else 10)
            assert facts["measured_version"] == str(measured) and view.study.prior_result
            assert view.study.prior_result.frozen_version == frozen
            assert facts["program_sha256"] == view.study.prior_result.source_sha256
            answer.update(
                trial={"length": 6 if prior == 10 else 7, "order": "ascending"},
                measured_version=facts["measured_version"],
                observed_comparisons=prior,
                rationale=f"The observed {prior} comparisons motivates testing another length.",
            )
        original = json.dumps(answer)
        turn = reserved.study.turn.model_dump(mode="json")
        turn.update(
            state="answered",
            actual_model=approval.model,
            ended_at=datetime.now(UTC).isoformat(),
            confirmed_submissions=1,
            response_sha256=sha256_text(original),
            thread_ref=f"double-thread-{n}",
            turn_ref=f"double-turn-{n}",
            orca_terminal_ref="engineering-only",
            stop_outcome="not_needed",
        )
        turn["usage"].update(input_tokens=0, output_tokens=0, incremental_cost=0)
        done = BridgeEvidence.model_validate(
            {**proof.model_dump(), "receipt": turn, "answer": original}
        )
        if n == 1:
            suspect = reserved.study.turn.model_copy(
                update={
                    "state": "send_unknown",
                    "ended_at": datetime.now(UTC),
                    "confirmed_submissions": None,
                    "stop_outcome": "unknown",
                    "orca_terminal_ref": "engineering-only",
                }
            )
            unknown = proof.model_copy(update={"receipt": suspect})
            reserved = host.command(
                ctx,
                goal,
                approval,
                pin,
                "finish",
                Command(expected_version=reserved.version_ref, evidence=unknown),
            )
            assert isinstance(reserved.study.detail, Waiting)
            with pytest.raises(Rejected, match="reservation_denied"):
                host.command(
                    ctx,
                    goal,
                    approval,
                    pin,
                    "reserve",
                    Command(expected_version=reserved.version_ref, evidence=proof),
                )
        view = host.command(
            ctx,
            goal,
            approval,
            pin,
            "finish",
            Command(expected_version=reserved.version_ref, evidence=done),
        )
        assert isinstance(view.study.detail, Proposed)
        # A different host connection can see the exact frozen plan before the measuring process starts.
        frozen = view.version_ref
        assert (
            SortStudyHost(database, store)
            .command(ctx, goal, approval, pin, "open", Command())
            .version_ref
            == frozen
        )
        if scenario == "revoked":
            with psycopg.connect(database) as db:
                db.execute(
                    "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE (project_id,id)=(%s,%s)",
                    (ctx.project, ctx.grant),
                )
            with pytest.raises(Rejected):
                host.command(ctx, goal, approval, pin, "advance", Command(expected_version=frozen))
            return
        if scenario == "expired":
            monkeypatch.setattr("eureka.sort_study._clock", lambda _: start.deadline)
            stopped = host.command(
                ctx, goal, approval, pin, "advance", Command(expected_version=frozen)
            )
            assert (
                isinstance(stopped.study.detail, Waiting)
                and stopped.study.detail.reason == "sort_window_expired"
            )
            assert stopped.study.permission.deadline == start.deadline
            return
        if scenario == "crash":

            def crash(_: Trial) -> None:
                raise RuntimeError("simulated_measurement_exit")

            monkeypatch.setattr("eureka.sort_study.read_trial", crash)
            with pytest.raises(RuntimeError, match="simulated_measurement_exit"):
                host.command(ctx, goal, approval, pin, "advance", Command(expected_version=frozen))
            recovered = host.command(ctx, goal, approval, pin, "open", Command())
            assert recovered.study.detail.event == "measurement_reserved"
            stopped = host.command(
                ctx, goal, approval, pin, "advance", Command(expected_version=recovered.version_ref)
            )
            assert (
                isinstance(stopped.study.detail, Waiting)
                and stopped.study.detail.reason == "sort_measurement_outcome_unresolved"
            )
            return
        if n == 1 and counterfactual:
            monkeypatch.setattr(
                "eureka.sort_study.read_trial",
                lambda trial: read_trial(trial).model_copy(update={"comparisons": 11}),
            )
        view = host.command(ctx, goal, approval, pin, "advance", Command(expected_version=frozen))
        monkeypatch.setattr("eureka.sort_study.read_trial", read_trial)
        measured = view.version_ref
        view = host.command(ctx, goal, approval, pin, "advance", Command(expected_version=measured))
        assert isinstance(view.study.detail, Judged)
        if n == 2:
            assert view.study.detail.judgment.actual.trial.length == (7 if counterfactual else 6)
        view = host.command(
            ctx, goal, approval, pin, "advance", Command(expected_version=view.version_ref)
        )
    assert (
        isinstance(view.study.detail, Waiting)
        and view.study.detail.reason == "two_round_budget_exhausted"
    )
    assert view.study.permission == start and view.version_ref != initial
    with host.authorized(ctx) as db:
        assert db.execute(
            """SELECT count(*) FROM research_version WHERE record_id=%s
            AND payload#>>'{bounded_study,turn,state}'='reserved'""",
            (view.study.run_ref,),
        ).fetchone() == (2,)
        assert db.execute(
            """SELECT count(*) FROM research_version WHERE record_id=%s
            AND payload#>>'{bounded_study,detail,event}'='proposed'""",
            (view.study.run_ref,),
        ).fetchone() == (2,)


@pytest.mark.parametrize("late", [False, True])
def test_single_orca_turn_host(
    database: str, objects: tuple[S3Client, S3Client], monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    config = enroll(database, "Observe the work performed on different local integer inputs")
    ctx, goal = config.context("manager"), config.ref("goal")
    host = OrcaStudyHost(database, MaterialStore(objects[1], QUARANTINE, MATERIALS))
    drain(EventWorker(database))
    view = host.command(ctx, goal, "open")
    blocked = host.command(ctx, goal, "block")
    assert blocked.study.turn.slots_consumed == 0 and blocked.study.detail.event == "waiting"
    assert view.prompt is not None and sha256_text(view.prompt) == view.study.turn.request_sha256
    proof = BridgeEvidence(
        request_sha256=view.study.turn.request_sha256, account_ref="fixture", coverage_ref="a" * 64
    )
    reserved = host.command(ctx, goal, "reserve", proof)
    with pytest.raises(Rejected, match="already_reserved"):
        host.command(ctx, goal, "reserve", proof)
    host.command(ctx, goal, "check")
    response = Proposal(
        question="Does the count change when the pair moves?",
        explanation="A",
        rival="B",
        trial=Trial(length=5, order="adjacent_swap"),
        predicted=5,
        rival_predicted=10,
        falsifier="A count different from five.",
    ).model_dump_json()
    turn = reserved.study.turn.model_dump(mode="json")
    turn.update(
        state="answered",
        ended_at=datetime.now(UTC).isoformat(),
        actual_model="test-double",
        response_sha256=sha256_text(response),
        turn_ref="test-turn",
        thread_ref="test-thread",
        confirmed_submissions=1,
        stop_outcome="not_needed",
    )
    turn["usage"].update(input_tokens=12, output_tokens=4, incremental_cost=0)
    done = BridgeEvidence.model_validate(
        {**proof.model_dump(), "receipt": turn, "answer": response}
    )
    with pytest.raises(Rejected, match="answer_mismatch"):
        host.command(ctx, goal, "finish", done.model_copy(update={"answer": "{}"}))
    missing = BridgeEvidence.model_validate(
        {
            **done.model_dump(),
            "receipt": {**turn, "usage": {**turn["usage"], "incremental_cost": None}},
        }
    )
    unresolved = host.command(ctx, goal, "finish", missing)
    assert (
        isinstance(unresolved.study.detail, Waiting)
        and unresolved.study.detail.reason == "orca_outcome_unresolved"
    )
    changed = BridgeEvidence.model_validate(
        {**done.model_dump(), "receipt": {**turn, "usage": {**turn["usage"], "input_tokens": 99}}}
    )
    with pytest.raises(Rejected, match="receipt_conflict"):
        host.command(ctx, goal, "finish", changed)
    if late:
        monkeypatch.setattr(
            "eureka.orca_study._clock",
            lambda _: reserved.study.permission.deadline + timedelta(seconds=1),
        )
    final = host.command(ctx, goal, "finish", done)
    assert final == host.command(ctx, goal, "finish", done)
    assert final.study.turn.slots_consumed == 1 and final.study.turn.usage.backend_requests is None
    with pytest.raises(Rejected, match="closed"):
        host.command(ctx, goal, "check")
    with host.authorized(ctx) as db:
        result = db.execute(
            """SELECT payload#>>'{bounded_study,detail,event}' FROM research_version
        WHERE project_id=%s AND record_id=%s ORDER BY revision""",
            (ctx.project, final.study.run_ref),
        ).fetchall()
    if late:
        assert (
            isinstance(final.study.detail, Waiting)
            and final.study.detail.reason == "orca_window_expired"
        )
        assert all(r[0] not in ("proposed", "judged") for r in result)
        return
    assert [r[0] for r in result] == [
        "observed",
        "waiting",
        "orca_turn",
        "orca_turn",
        "waiting",
        "orca_turn",
        "proposed",
        "observed",
        "judged",
        "waiting",
    ]


class Double:
    def __init__(self, *, timeout: bool = False) -> None:
        self.replies: dict[UUID, ModelReply] = {}
        self.contexts: list[ModelInput] = []
        self.timeout = timeout
        self.reconciled = False

    def propose(self, request_ref: UUID, context: ModelInput) -> ModelReply:
        assert request_ref not in self.replies
        self.contexts.append(context)
        n = 5 + len(context.judgments)
        prior = context.observations[-1].comparisons
        proposal = Proposal(
            question=f"Does the trend after {prior} comparisons persist at {n}?",
            explanation="Linear trend",
            rival="Pair count",
            trial=Trial(length=n, order="descending"),
            predicted=n - 1,
            rival_predicted=n * (n - 1) // 2,
            falsifier="Observed value outside the linear forecast",
        )
        reply = ModelReply(
            proposal=proposal,
            receipt=UsageReceipt(
                request_ref=request_ref,
                channel="engineering_double",
                disposition="settled",
                model="offline-double@1",
                account_ref="engineering",
                coverage_ref="local-only",
                provider_receipt_ref=str(request_ref),
                input_tokens=0,
                output_tokens=0,
                incremental_cost=0,
            ),
        )
        self.replies[request_ref] = reply
        if self.timeout:
            raise TimeoutError
        return reply

    def lookup(self, request_ref: UUID) -> ModelReply | None:
        return self.replies.get(request_ref) if self.reconciled else None


def enroll(database: str, title: str, *, practice: bool = False) -> PrivateConfig:
    now = datetime.now(UTC)
    c = PrivateConfig.model_validate(
        dict(
            version=1,
            lineage=uuid4(),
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
    with psycopg.connect(database) as db:
        install_project(
            db,
            c,
            source_version(c),
            None,
            2,
            False,
            False,
            bounded_goal=title,
            bounded_practice=practice,
        )
    return c


def test_bounded_practice(database: str, objects: tuple[S3Client, S3Client]) -> None:
    c = enroll(database, "Exercise local ordering in development", practice=True)
    other = enroll(database, "Keep the original study private")
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    drain(EventWorker(database))
    manager, staff, goal = c.context("manager"), c.context("staff"), c.ref("goal")
    host = PracticeHost(database, store)
    spec = PracticeInput(
        purpose="development_practice",
        slot=uuid4(),
        ranks=(2, 0, 3, 1),
        predictions=Predictions(primary=5, rival=6),
    )
    with pytest.raises(Rejected, match="development_practice_required"):
        host.allocate(other.context("manager"), other.ref("goal"), spec)
    with pytest.raises(Rejected, match="practice_requires_bounded_observation"):
        host.allocate(manager, goal, spec)
    with pytest.raises(Rejected, match="practice_channel_forbidden"):
        OrcaStudyHost(database, store).command(manager, goal, "open")
    baseline = host.run(manager, goal)
    with pytest.raises(Rejected):
        host.allocate(staff, goal, spec)
    with pytest.raises(Rejected):
        host.allocate(other.context("manager"), goal, spec)
    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = list(
            pool.map(
                lambda _: PracticeHost(database, store).allocate(manager, goal, spec), range(2)
            )
        )
    allocated = versions[0]
    assert allocated == versions[1]
    with pytest.raises(Rejected, match="practice_reading_pending"):
        host.blind(staff, goal, spec.slot)
    with pytest.raises(Rejected, match="duplicate_practice_condition"):
        host.allocate(manager, goal, spec.model_copy(update={"slot": uuid4()}))
    with pytest.raises(Rejected, match="practice_slot_conflict"):
        host.allocate(manager, goal, spec.model_copy(update={"ranks": (1, 3, 0, 2)}))
    with pytest.raises(Rejected, match="practice_allocation_mismatch"):
        host.measure(manager, goal, spec.slot, uuid4())
    with pytest.raises(Rejected):
        host.measure(staff, goal, spec.slot, allocated)
    with ThreadPoolExecutor(max_workers=2) as pool:
        measured = list(
            pool.map(
                lambda _: PracticeHost(database, store).measure(
                    manager, goal, spec.slot, allocated
                ),
                range(2),
            )
        )
    recovered = PracticeHost(database, store)
    assert measured[0] == measured[1] == recovered.measure(manager, goal, spec.slot, allocated)
    assert recovered.allocate(manager, goal, spec) == allocated
    assert recovered.run(manager, goal) == baseline
    assert recovered.blind(staff, goal, spec.slot).model_dump(mode="json") == {
        "purpose": "development_practice",
        "slot": str(spec.slot),
        "predictions": {"primary": 5, "rival": 6},
        "comparisons": 5,
        "verdict": "primary_only",
    }
    with pytest.raises(Rejected):
        recovered.blind(c.context("owner"), goal, spec.slot)
    with pytest.raises(Rejected):
        recovered.exposure(staff, goal)
    exposure = recovered.exposure(manager, goal)
    assert isinstance(exposure["records"], list)
    allocation, reading = exposure["records"]
    assert allocation["version_ref"] == reading["allocation_version"] == str(allocated)
    assert allocation["ranks"] == [2, 0, 3, 1]
    assert reading["version_ref"] == str(measured[0])
    with host.authorized(manager) as db:
        assert db.execute("SELECT count(*) FROM bounded_engineering_slot").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM research_version WHERE payload#>>'{bounded_study,schema_version}'='bounded-study@2'"
        ).fetchone() == (0,)
        binding = host.enrollment(db, manager, goal)
        assert exposure["source"] == {
            "id": str(binding.source.id),
            "sha256": binding.source.sha256,
            "version": binding.source.version,
            "visibility": "public",
        }
    token = uuid4().hex
    reads = ResearchReads(
        database,
        manager.project,
        uuid4().hex,
        (credential(staff, token, (Scope.RESEARCH_READ, Scope.OPERATIONS_READ)),),
    )
    records = reads.research_foundation(token, "", goal)["records"]
    assert {str(allocated), str(measured[0])}.isdisjoint(r["version_ref"] for r in records)
    assert any(r["version_ref"] == str(baseline) for r in records)
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE (project_id,id)=(%s,%s)",
            (manager.project, manager.grant),
        )
    with pytest.raises(Rejected):
        recovered.measure(manager, goal, spec.slot, allocated)


@pytest.mark.parametrize("scenario", ["replay", "timeout", "deadline", "revoked"])
def test_bounded_host(database: str, objects: tuple[S3Client, S3Client], scenario: str) -> None:
    c = enroll(database, "Investigate finite changes in local ordering work")
    store = MaterialStore(objects[1], QUARANTINE, MATERIALS)
    goal = c.ref("goal")
    ctx = c.context("manager")
    real = BoundedHost(database, store)
    with pytest.raises(Rejected, match="bounded_goal_event_pending"):
        real.run(ctx, goal)
    drain(EventWorker(database))
    wait_ref = real.run(ctx, goal)
    assert BoundedHost(database, store).run(ctx, goal) == wait_ref
    with real.authorized(ctx) as db:
        history = real.history(db, ctx, goal)
        assert db.execute("SELECT count(*) FROM bounded_engineering_slot").fetchone() == (0,)
    assert [e.detail.event for _, e in history] == ["observed", "waiting"]
    wait = history[-1][1]
    assert isinstance(wait.detail, Waiting) and wait.detail.receipt
    assert wait.permission.calls_used is None and wait.detail.receipt.disposition == "not_sent"
    token = uuid4().hex
    reads = ResearchReads(
        database,
        ctx.project,
        uuid4().hex,
        (credential(c.context("staff"), token, (Scope.RESEARCH_READ, Scope.OPERATIONS_READ)),),
    )
    records = reads.research_foundation(token, "", goal)["records"]
    assert any(
        r["version_ref"] == str(wait_ref)
        and r["payload"]["bounded_study"] == wait.model_dump(mode="json")
        for r in records
    )

    double = Double(timeout=scenario in ("timeout", "revoked"))
    with pytest.raises(Rejected, match="bounded_channel_mismatch"):
        BoundedHost(database, store, engineering_double=double).run(ctx, goal)
    scoped = ResearchReads(
        database,
        ctx.project,
        uuid4().hex,
        (credential(c.context("staff"), token, (Scope.RESEARCH_READ,)),),
    )
    assert all(
        "bounded_study" not in r["payload"]
        for r in scoped.research_foundation(token, "", goal)["records"]
    )
    c = enroll(database, "Study finite changes using an isolated engineering channel")
    drain(EventWorker(database))
    goal, ctx = c.ref("goal"), c.context("manager")

    def run() -> UUID:
        return BoundedHost(database, store, engineering_double=double).run(ctx, goal)

    if scenario == "deadline":
        with psycopg.connect(database) as db:
            db.execute(
                "INSERT INTO bounded_engineering_slot VALUES (1,clock_timestamp()-interval '30 minutes')"
            )
            db.execute("INSERT INTO bounded_engineering_settlement VALUES (1)")
        run()
        assert not double.replies
        return
    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = list(pool.map(lambda _: run(), range(2)))
    assert versions[0] == versions[1]
    if scenario == "revoked":
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE (project_id,id)=(%s,%s)",
                (ctx.project, ctx.grant),
            )
        with pytest.raises(Rejected):
            run()
        assert len(double.replies) == 1
        return
    host = BoundedHost(database, store, engineering_double=double)
    if scenario == "timeout":
        with host.authorized(ctx) as db:
            unknown = host.history(db, ctx, goal)[-1][1]
        assert isinstance(unknown.detail, Waiting) and unknown.detail.receipt
        assert (
            unknown.detail.receipt.incremental_cost is None and unknown.permission.calls_used == 1
        )
        second = enroll(database, "Separate approved goal on the same shared rehearsal meter")
        drain(EventWorker(database))
        other_ctx = second.context("manager")
        other_goal = second.ref("goal")
        host.run(other_ctx, other_goal)
        assert len(double.replies) == 1
        with pytest.raises(Rejected):
            host.run(other_ctx, goal)
        double.reconciled = True
        double.timeout = False
        run()
        host.run(other_ctx, other_goal)
    assert len(double.replies) == 8
    assert [len(item.judgments) for item in double.contexts] == list(range(8))
    with host.authorized(ctx) as db:
        history = host.history(db, ctx, goal)
        assert db.execute("SELECT count(*) FROM bounded_engineering_settlement").fetchone() == (8,)
    assert all(
        entry.previous_version_ref == history[i - 1][0] for i, (_, entry) in enumerate(history) if i
    )
    assert (
        sum(
            isinstance(e.detail, Judged) and e.detail.judgment.verdict == "rival_only"
            for _, e in history
        )
        == 8
    )
    final = history[-1][1]
    assert final.permission.calls_used == 8 and isinstance(final.detail, Waiting)
    assert final.detail.reason == "shared_budget_exhausted"
    with pytest.raises(DBAPIError, match="Bounded study history exists"):
        command.downgrade(Config("alembic.ini"), "m021_counter_runs")


@pytest.mark.parametrize(
    "scenario", ["auto", "late", "unverified", "revoked_grant", "unknown_usage"]
)
def test_time_window_subscription(
    database: str,
    objects: tuple[S3Client, S3Client],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
) -> None:
    import importlib
    import json
    from argparse import Namespace

    from eureka.dare.subscription_window import SubscriptionApproval
    from eureka.sort_study import Command, Operation, SortStudyHost

    project = enroll(database, "Investigate the work of the public sorting process.")
    goal, ctx = project.ref("goal"), project.context("manager")
    drain(EventWorker(database))
    host = SortStudyHost(database, MaterialStore(objects[1], QUARANTINE, MATERIALS))
    start = datetime.now(UTC)
    seconds = 1800
    release = SubscriptionApproval.model_validate(
        dict(
            schema_version="subscription-window@1",
            decision="owner_released_local_subscription",
            owner_event="synthetic_release",
            study=uuid4(),
            project=ctx.project,
            goal=goal,
            grant=ctx.grant,
            goal_sha256=sha256_text("Investigate the work of the public sorting process."),
            candidate="a" * 40,
            runtime_image="sha256:" + "c" * 64,
            client="local_orca_codex_cli",
            client_version="0.174.0",
            client_sha256="d" * 64,
            account_ref="test",
            orca_account=uuid4(),
            model="gpt-6.2-sol",
            effort="medium",
            destination="existing_chatgpt_subscription",
            inputs="public_synthetic_sort_counts_and_verified_results",
            incremental_cost_limit=0,
            issued_at=start,
            not_after=start + timedelta(seconds=seconds),
            window_seconds=seconds,
        )
    )
    pin = sha256_text(release.model_dump_json())
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_sort_study")
    runner = bridge.Transport(
        tmp_path,
        Namespace(
            subscription=release.study,
            container="0" * 64,
            project=str(ctx.project),
            account="test",
            approval_sha256=pin,
        ),
    )

    def request(
        op: Operation, version: str | None = None, evidence: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        command = Command.model_validate(dict(expected_version=version, evidence=evidence))
        return host.command(ctx, goal, release, pin, op, command).model_dump(mode="json")

    monkeypatch.setattr(runner, "host", request)

    def admission() -> dict[str, str]:
        if scenario == "unverified":
            raise RuntimeError("subscription_scope_unverified")
        return {"source": "offline"}

    monkeypatch.setattr(runner, "coverage", admission)
    if scenario == "revoked_grant":
        opened = request("open")
        hint = opened["study"]["turn"]
        held = request(
            "reserve",
            opened["version_ref"],
            dict(
                request_sha256=hint["request_sha256"],
                account_ref=release.account_ref,
                coverage_ref="e" * 64,
            ),
        )
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s", (ctx.grant,)
            )
        for op in ("open", "check", "advance"):
            with pytest.raises(Rejected):
                request(op, held["version_ref"])
        with psycopg.connect(database) as db:
            row = db.execute(
                """SELECT payload->'bounded_study'->'turn'->>'state' FROM research_version
                WHERE project_id=%s AND record_id=%s ORDER BY revision DESC LIMIT 1""",
                (ctx.project, release.study),
            ).fetchone()
            assert row == ("reserved",)
        return
    if scenario == "unknown_usage":
        opened = request("open")
        proof = dict(
            request_sha256=opened["study"]["turn"]["request_sha256"],
            account_ref=release.account_ref,
            coverage_ref="e" * 64,
        )
        held = request("reserve", opened["version_ref"], proof)
        raw_answer = json.dumps(
            dict(
                action="stop",
                reason="Synthetic natural completion",
                proposal=None,
                measured_version=None,
                observed_comparisons=None,
            )
        )
        receipt = {
            **held["study"]["turn"],
            "state": "answered",
            "confirmed_submissions": 1,
            "ended_at": datetime.now(UTC).isoformat(),
            "thread_ref": "test-thread",
            "turn_ref": "test-turn",
            "actual_model": release.model,
            "stop_outcome": "not_needed",
            "response_sha256": sha256_text(raw_answer),
        }
        evidence = {**proof, "receipt": receipt, "answer": raw_answer}
        unresolved = request("finish", held["version_ref"], evidence)
        assert unresolved["study"]["detail"]["reason"] == "orca_outcome_unresolved"
        other = release.model_copy(update={"study": uuid4()})
        other_pin = sha256_text(other.model_dump_json())
        with pytest.raises(Rejected, match="subscription_run_unsettled"):
            host.command(ctx, goal, other, other_pin, "open", Command())
        wrong = {
            **receipt,
            "turn_ref": "different",
            "usage": {
                **receipt["usage"],
                "input_tokens": 10,
                "output_tokens": 5,
                "incremental_cost": 0,
            },
        }
        with pytest.raises(Rejected):
            request("finish", unresolved["version_ref"], {**evidence, "receipt": wrong})
        known = {**receipt, "usage": wrong["usage"]}
        done = request("finish", unresolved["version_ref"], {**evidence, "receipt": known})
        assert done["study"]["detail"]["reason"] == "model_stop"
        assert host.command(ctx, goal, other, other_pin, "open", Command()).study.round_number == 1
        return
    turns = []

    def submit(view: dict[str, Any], journal: Any) -> None:
        study = view["study"]
        turn = study["turn"]
        journal.send_once(turn["request_sha256"])
        turns.append(turn["request_ref"])
        n = study["round_number"]
        prior = study["prior_result"]
        assert study["permission"]["deadline"] == release.model_dump(mode="json")["not_after"]
        data = json.loads(view["prompt"].split("\n")[-1])
        assert data["verified_result"] == prior
        if prior:
            assert prior["actual"] in data["previous_public_readings"]
        length = n + 4
        count = length * (length - 1) // 2
        choice = dict(
            action="stop" if n == 5 else "experiment",
            reason="Sufficient public comparison evidence"
            if n == 5
            else "Distinguish the remaining explanations.",
            measured_version=prior["measured_version"] if prior else None,
            observed_comparisons=prior["actual"]["comparisons"] if prior else None,
            proposal=None
            if n == 5
            else dict(
                question="Does descending input show quadratic comparison work?",
                explanation="Scan the sorted prefix",
                rival="One comparison per item",
                trial=dict(length=length, order="descending"),
                predicted=count,
                rival_predicted=length - 1,
                falsifier="A count different from the forecast",
            ),
        )
        answer = json.dumps(choice)
        end = datetime.now(UTC)
        receipt = {
            **turn,
            "state": "answered",
            "confirmed_submissions": 1,
            "ended_at": end.isoformat(),
            "thread_ref": f"synthetic-{n}",
            "turn_ref": f"synthetic-turn-{n}",
            "actual_model": release.model,
            "stop_outcome": "not_needed",
            "response_sha256": sha256_text(answer),
            "usage": {
                **turn["usage"],
                "input_tokens": 20,
                "output_tokens": 10,
                "incremental_cost": 0,
            },
        }
        journal.fact("delivery", {**runner.proof(view), "answer": answer, "receipt": receipt})
        if scenario == "late":
            raise OSError("simulated lost controller after durable native receipt")

    monkeypatch.setattr(runner, "submit", submit)
    if scenario == "late":
        with pytest.raises(OSError, match="lost controller"):
            runner._drive()
        frozen = request("open")
        assert frozen["study"]["turn"]["state"] == "reserved"
        with pytest.raises(Rejected, match="unsettled"):
            host.command(
                ctx,
                goal,
                release.model_copy(update={"study": uuid4()}),
                "b" * 64,
                "open",
                Command(),
            )
        monkeypatch.setattr("eureka.sort_study._clock", lambda db: release.not_after)
        with pytest.raises(Rejected, match="closed"):
            request("check", frozen["version_ref"])
        finished = runner._drive()
        assert finished["detail"]["reason"] == "sort_window_expired" and len(turns) == 1
        settled = request("open")
        assert (
            settled["study"]["turn"]["state"] == "answered"
            and settled["study"]["turn"]["usage"]["backend_requests"] is None
        )
        with pytest.raises(Rejected):
            request("reserve", settled["version_ref"])
    else:
        finished = runner._drive()
        if scenario == "unverified":
            assert finished["detail"]["reason"] == "subscription_coverage_unverified" and not turns
        else:
            assert len(set(turns)) == 5 and finished["detail"]["reason"] == "model_stop"
            assert finished["round"] == 5
    assert runner._drive() == finished
    with psycopg.connect(database) as db:
        entries = db.execute(
            """SELECT payload->'bounded_study',links FROM research_version WHERE (project_id,record_id)=(%s,%s) ORDER BY revision""",
            (ctx.project, release.study),
        ).fetchall()
        assert len({entry["permission"]["deadline"] for entry, _ in entries}) == 1
        assert all(
            entry["previous_version_ref"] in [edge["version_ref"] for edge in links]
            for entry, links in entries
        )
        assert sum(entry["detail"]["event"] == "judged" for entry, _ in entries) == (
            4 if scenario == "auto" else 0
        )
