"""Normal goal bootstrap, durable call reservations and versioned results on PG/S3."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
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
