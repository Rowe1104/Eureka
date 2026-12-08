"""The agenda runs on private PG/S3 and accepts only an original-key offline proposal."""

import hashlib
import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client

from eureka.agenda import AgendaInput, AgendaRequest, Replay, ReplayProposer
from eureka.agenda_dispatch import AgendaDispatchHost, DispatchView, release_record
from eureka.agenda_host import AgendaHost
from eureka.dare.agenda_admission import AgendaRelease, NativeMeter
from eureka.dare.agenda_contracts import (
    AgendaAnswer,
    AgendaAudit,
    Direction,
    Discriminator,
    Explanation,
    ReplayOrigin,
)
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.decision import choose
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_research import PostgresResearch
from eureka.material_buckets import MATERIALS, QUARANTINE

from .authority_support import next_command
from .test_decisions import register_policy
from .test_research import setup_case


def test_agenda_replay(
    database: str, objects: tuple[S3Client, S3Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, proxy = objects
    raw = b'{"schema_version":"wp02.observations.v1","outcome":"ticks","rows":[{"features":{"size":1},"value":2},{"features":{"size":2},"value":4}]}'

    def put(project: UUID, ref: UUID) -> tuple[str, str, int]:
        version = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{ref}", Body=raw, ContentType="application/json"
        )["VersionId"]
        return version, hashlib.sha256(raw).hexdigest(), len(raw)

    case = setup_case(database, public_object=put)
    with psycopg.connect(database) as db:
        register_policy(db, case, 1)
        for unit in ("seconds", "actions"):
            db.execute(
                """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
                window_ref,starts_at,ends_at,limit_units) VALUES (%s,%s,'resource',%s,%s,0,%s,'-infinity','infinity',50)""",
                (case.ctx.project, uuid4(), case.ctx.project, unit, uuid4()),
            )
    goal = replace(case.goal, question="Understand the behavior of a local timing program")
    PostgresResearch(database).create_goal(next_command(case.ctx, 0), goal)
    ctx = next_command(case.ctx, 0)
    spec = AgendaRequest(goal=goal.id, sources=(case.source,))
    store = MaterialStore(proxy, QUARANTINE, MATERIALS)
    host = AgendaHost(database, store)
    with pytest.raises(Rejected):
        host.freeze(replace(ctx, grant=uuid4()), spec)
    for source in (case.hidden, case.restricted, uuid4()):
        with pytest.raises(Rejected):
            host.freeze(ctx, spec.model_copy(update={"sources": (source,)}))
    pending, visible = host.freeze(ctx, spec)
    assert case.method in visible.approved_methods
    assert str(case.hidden) not in visible.prompt() and str(case.restricted) not in visible.prompt()
    assert visible.sources[0].source.sha256 == hashlib.sha256(raw).hexdigest()

    def audit(ref: UUID) -> AgendaAudit:
        with psycopg.connect(database) as db:
            row = db.execute(
                "SELECT payload->'agenda' FROM research_version WHERE version_ref=%s", (ref,)
            ).fetchall()[0]
            return AgendaAudit.model_validate(row[0])

    assert audit(pending).status == "awaiting_replay" and audit(pending).provider_receipt is None
    assert AgendaHost(database, store).freeze(ctx, spec) == (pending, visible)
    item = Direction(
        question="Does setup carry a fixed cost?",
        why_now="Two measured input sizes",
        novelty_or_gap="Origin has not been measured",
        source_refs=(case.source,),
        hypotheses=(
            Explanation(
                mechanism="Fixed setup cost",
                prediction=2,
                falsifier="Zero ticks at empty input",
                scope="Empty input",
                uncertainty="One clock",
            ),
            Explanation(
                mechanism="Linear cost only",
                prediction=0,
                falsifier="Positive empty-input ticks",
                scope="Empty input",
                uncertainty="Startup variance",
            ),
        ),
        experiment=Discriminator(
            intervention="Empty the input",
            control="Retain size two",
            measurement="Elapsed ticks",
            stop_condition="After a paired measurement",
        ),
        required_method=case.method,
        resource_estimate={"actions": 1, "seconds": 10},
        next_action="Compare both predicted counts",
    )
    alternative = item.model_copy(
        update={"question": "Does duplication change elapsed ticks?", "required_method": uuid4()}
    )
    response = AgendaAnswer(
        request_ref=visible.request_ref,
        context_sha256=visible.digest,
        candidates=(alternative, item),
    )
    replay = Replay(format="synthetic_json", content=response.model_dump_json())
    with pytest.raises(Rejected, match="binding_mismatch"):
        host.replay(
            ctx,
            spec,
            replay.model_copy(
                update={
                    "content": response.model_copy(
                        update={"request_ref": uuid4()}
                    ).model_dump_json()
                }
            ),
        )
    partial = Replay(
        format="codex_exec_jsonl",
        content=json.dumps({"type": "thread.started", "thread_id": str(uuid4())}),
    )
    with pytest.raises(Rejected, match="receipt_pending"):
        host.replay(ctx, spec, partial)
    ref = host.replay(ctx, spec, replay)
    result = audit(ref)
    assert result.status == "selected" and result.choice and result.snapshot and result.origin
    assert result.provider_receipt is None and result.research_calls == result.incremental_cost == 0
    assert result.origin.content_sha256 == replay.digest
    assert result.choice == choose(result.snapshot)
    rejected, winner = result.snapshot["candidates"]
    assert result.choice["winner"] == winner["intent"]
    assert rejected["blocked"] == "missing_method" and winner["facts"]["review"]
    selected = host.selected(ctx, goal.id, ref)
    assert selected.selection_version == ref and selected.context_version == pending
    assert selected.unit_version == UUID(winner["intent"]) and selected.review_version == UUID(
        winner["facts"]["review"]
    )
    assert selected.proposal == item and selected.source_versions == tuple(
        s.source for s in visible.sources
    )
    assert result.candidates[winner["facts"]["candidate_index"]].question == item.question
    assert AgendaHost(database, store).replay(ctx, spec, replay) == ref
    with pytest.raises(Rejected, match="command_conflict"):
        host.replay(ctx, spec, replay.model_copy(update={"content": replay.content + " "}))
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM budget_ledger").fetchall() == [(0,)]
        assert db.execute("SELECT count(*) FROM run").fetchall() == [(0,)]
    fresh = next_command(ctx, 0)
    _, next_input = host.freeze(fresh, spec)
    answer = response.model_copy(
        update={"request_ref": next_input.request_ref, "context_sha256": next_input.digest}
    )
    events = [
        {"type": "thread.started", "thread_id": str(uuid4())},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": answer.model_dump_json()},
        },
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 20}},
    ]
    stream = Replay(format="codex_exec_jsonl", content="\n".join(map(json.dumps, events)))
    again = audit(host.replay(fresh, spec, stream))
    assert (
        again.status == "waiting"
        and again.origin
        and again.origin.thread_ref
        and again.provider_receipt is None
    )
    assert again.choice and set(o["reason_code"] for o in again.choice["intents"].values()) >= {
        "duplicate"
    }
    host.retract_research_version(
        next_command(ctx, 0), selected.review_version, "Synthetic audit withdrawn"
    )
    with pytest.raises(Rejected, match="withdrawn_reference"):
        host.selected(ctx, goal.id, ref)
    retry = next_command(ctx, 0)
    _, reopened = host.freeze(retry, spec)
    over = item.model_copy(
        update={
            "question": "Unfunded candidate",
            "resource_estimate": {str(i) + "z" * 500: 1 for i in range(12)},
        }
    )
    rebound = response.model_copy(
        update={
            "request_ref": reopened.request_ref,
            "context_sha256": reopened.digest,
            "candidates": (over, item),
        }
    )
    thread, turn = uuid4(), uuid4()
    capture = Replay(
        format="codex_thread_read",
        content=json.dumps(
            dict(
                thread_ref=str(thread),
                turn_ref=str(turn),
                model="synthetic-model-id",
                prompt_sha256=hashlib.sha256(reopened.prompt().encode()).hexdigest(),
                answer=rebound.model_dump_json(),
            )
        ),
    )
    recovered = audit(host.replay(retry, spec, capture))
    assert recovered.status == "selected" and recovered.origin and recovered.origin.turn_ref == turn
    assert (
        recovered.origin.reported_model == "synthetic-model-id"
        and recovered.provider_receipt is None
    )
    assert recovered.snapshot and recovered.snapshot["candidates"][0]["blocked"] == "budget"
    native_ctx = next_command(ctx, 0)
    _exercise_dispatch(AgendaDispatchHost(database, store), native_ctx, spec, item)
    denied = next_command(ctx, 0)
    _, last = host.freeze(denied, spec)
    last_replay = Replay(
        format="synthetic_json",
        content=response.model_copy(
            update={"request_ref": last.request_ref, "context_sha256": last.digest}
        ).model_dump_json(),
    )
    original = ReplayProposer.propose

    def revoke(proposer: ReplayProposer, data: AgendaInput) -> tuple[ReplayOrigin, AgendaAnswer]:
        parsed = original(proposer, data)
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE grant_record SET revoked_at=clock_timestamp() WHERE id=%s", (ctx.grant,)
            )
        return parsed

    monkeypatch.setattr(ReplayProposer, "propose", revoke)
    with pytest.raises(Rejected):
        host.replay(denied, spec, last_replay)
    with pytest.raises(Rejected):
        host.replay(ctx, spec, replay)


def _exercise_dispatch(
    host: AgendaDispatchHost, ctx: CommandContext, spec: AgendaRequest, item: Direction
) -> None:
    _, visible = host.freeze(ctx, spec)
    now = datetime.now(UTC)
    release = AgendaRelease(
        owner_event="isolated engineering fixture",
        project=ctx.project,
        goal=spec.goal,
        grant=ctx.grant,
        candidate="a" * 40,
        runtime_image="sha256:" + "c" * 64,
        request_ref=visible.request_ref,
        context_sha256=visible.digest,
        client_sha256="b" * 64,
        client="codex-cli-0.174.0",
        model="gpt-6.2-astra",
        account="no_credentials",
        destination="credential_free_loopback",
        max_submissions=1,
        max_requests=1,
        max_tokens=5,
        incremental_cost=0,
        valid_from=now - timedelta(seconds=1),
        deadline=now + timedelta(minutes=5),
    )
    raw = release.model_dump_json().encode()
    pin = hashlib.sha256(raw).hexdigest()

    def approval() -> tuple[str, AgendaRelease]:
        return pin, release_record(raw, pin, release.candidate)

    with pytest.raises(Rejected, match="pin_mismatch"):
        release_record(raw, "f" * 64, release.candidate)
    with pytest.raises(Rejected, match="candidate_changed"):
        release_record(raw, pin, "d" * 40)
    with pytest.raises(Rejected, match="hard_meter_unavailable"):
        host.native(
            ctx,
            spec,
            "reserve",
            lambda: (
                pin,
                release.model_copy(update={"destination": "existing_chatgpt_subscription"}),
            ),
        )
    with pytest.raises(Rejected, match="binding_mismatch"):
        host.native(
            ctx,
            spec,
            "reserve",
            lambda: (pin, release.model_copy(update={"account": "unexpected"})),
        )
    sent = host.native(ctx, spec, "reserve", approval)
    assert sent.prompt == visible.prompt() and sent.submission.state == "reserved_unknown"
    again = host.native(ctx, spec, "reserve", approval)
    assert again.reservation == sent.reservation and again.prompt is None
    with pytest.raises(Rejected, match="reservation_mismatch"):
        host.native(ctx, spec, "check", approval, reservation=uuid4())
    other_ctx = replace(ctx, command_id=uuid4())
    _, later = host.freeze(other_ctx, spec)
    new_release = release.model_copy(
        update={"request_ref": later.request_ref, "context_sha256": later.digest}
    )
    with pytest.raises(Rejected, match="original_request_unsettled"):
        host.native(other_ctx, spec, "reserve", lambda: ("c" * 64, new_release))
    checked = host.native(ctx, spec, "check", approval, reservation=sent.reservation)
    assert checked.prompt is None
    first = item.model_copy(update={"question": "Does a second cold start take longer?"})
    # An additional ambiguous candidate with the same question must not invalidate this batch.
    left, right = first.hypotheses
    ambiguous = first.model_copy(
        update={"hypotheses": (left, right.model_copy(update={"prediction": left.prediction}))}
    )
    answer = AgendaAnswer(
        request_ref=visible.request_ref,
        context_sha256=visible.digest,
        candidates=(first, ambiguous),
    )
    thread, turn = uuid4(), uuid4()
    data = dict(
        thread_ref=thread,
        turn_ref=turn,
        model="gpt-6.2-astra",
        prompt_sha256=hashlib.sha256(visible.prompt().encode()).hexdigest(),
    )
    replay = Replay(
        format="codex_thread_read",
        content=json.dumps({**data, "answer": answer.model_dump_json()}, default=str),
    )
    meter = NativeMeter.model_validate(
        {
            **data,
            "release_sha256": pin,
            "request_ref": visible.request_ref,
            "local_requests": 1,
            "input_tokens": 4,
            "output_tokens": 1,
        }
    )
    with pytest.raises(Rejected, match="reservation_owned"):
        host.replay(ctx, spec, replay)
    with pytest.raises(Rejected, match="meter_mismatch"):
        host.native(
            ctx,
            spec,
            "finish",
            approval,
            reservation=sent.reservation,
            replay=replay,
            meter=meter.model_copy(update={"input_tokens": 6}),
        )
    final = host.native(
        ctx, spec, "finish", approval, reservation=sent.reservation, replay=replay, meter=meter
    )
    assert final.submission.selection_version and final.submission.state == "settled_loopback"
    assert host.selected(ctx, spec.goal, final.submission.selection_version).proposal == first
    assert (
        host.native(
            ctx, spec, "finish", approval, reservation=sent.reservation, replay=replay, meter=meter
        )
        == final
    )
    with pytest.raises(Rejected, match="reservation_mismatch"):
        host.native(ctx, spec, "finish", approval, reservation=uuid4(), replay=replay, meter=meter)

    # A known native turn with a malformed proposal settles once and frees the project.
    original = host.native(other_ctx, spec, "reserve", lambda: ("c" * 64, new_release))
    malformed_data = {
        **data,
        "prompt_sha256": hashlib.sha256(later.prompt().encode()).hexdigest(),
        "thread_ref": uuid4(),
        "turn_ref": uuid4(),
    }
    malformed = Replay(
        format="codex_thread_read",
        content=json.dumps({**malformed_data, "answer": "{}"}, default=str),
    )
    spent = meter.model_copy(
        update={**malformed_data, "request_ref": later.request_ref, "release_sha256": "c" * 64}
    )

    def settle() -> DispatchView:
        return host.native(
            other_ctx,
            spec,
            "finish",
            lambda: ("c" * 64, new_release),
            reservation=original.reservation,
            replay=malformed,
            meter=spent,
        )

    refused = settle()
    assert (
        refused == settle()
        and refused.submission.meter == spent
        and refused.submission.selection_version
    )
    with pytest.raises(Rejected, match="selection_unavailable"):
        host.selected(other_ctx, spec.goal, refused.submission.selection_version)
    third_ctx = replace(ctx, command_id=uuid4())
    _, third = host.freeze(third_ctx, spec)
    released = release.model_copy(
        update={"request_ref": third.request_ref, "context_sha256": third.digest}
    )
    deadline = datetime.now(UTC) + timedelta(seconds=5)
    released = released.model_copy(update={"deadline": deadline})
    raw_third = released.model_dump_json().encode()
    pin_third = hashlib.sha256(raw_third).hexdigest()

    def third_approval() -> tuple[str, AgendaRelease]:
        return pin_third, release_record(raw_third, pin_third, released.candidate)

    ticket = host.native(third_ctx, spec, "reserve", third_approval)
    assert ticket.prompt == third.prompt()
    third_data = {
        **data,
        "prompt_sha256": hashlib.sha256(third.prompt().encode()).hexdigest(),
        "thread_ref": uuid4(),
        "turn_ref": uuid4(),
    }
    timely = answer.model_copy(
        update={"request_ref": third.request_ref, "context_sha256": third.digest}
    )
    late_replay = Replay(
        format="codex_thread_read",
        content=json.dumps({**third_data, "answer": timely.model_dump_json()}, default=str),
    )
    late_meter = meter.model_copy(
        update={**third_data, "request_ref": third.request_ref, "release_sha256": pin_third}
    )
    time.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()) + 0.05)
    restarted = AgendaDispatchHost(host._conninfo, host.store)
    lookup = restarted.native(third_ctx, spec, "reserve", third_approval)
    assert lookup.prompt is None and lookup.reservation == ticket.reservation
    with pytest.raises(Rejected, match="release_expired"):
        restarted.native(third_ctx, spec, "check", third_approval, reservation=ticket.reservation)
    with pytest.raises(Rejected):
        restarted.native(third_ctx, spec, "finish", third_approval, reservation=ticket.reservation)
    with pytest.raises(Rejected):
        restarted.native(
            third_ctx,
            spec,
            "finish",
            third_approval,
            reservation=ticket.reservation,
            replay=late_replay,
            meter=late_meter.model_copy(update={"thread_ref": uuid4()}),
        )

    def deliver_late() -> DispatchView:
        return restarted.native(
            third_ctx,
            spec,
            "finish",
            third_approval,
            reservation=ticket.reservation,
            replay=late_replay,
            meter=late_meter,
        )

    reconciled = deliver_late()
    assert reconciled == deliver_late() and reconciled.prompt is None
    assert (
        reconciled.submission.state == "reconciled_after_deadline"
        and reconciled.submission.selection_version is None
    )
    assert (
        reconciled.submission.meter == late_meter
        and reconciled.submission.response_sha256 == late_replay.digest
    )
