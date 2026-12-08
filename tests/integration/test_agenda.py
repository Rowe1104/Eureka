"""The agenda runs on private PG/S3 and accepts only an original-key offline proposal."""

import hashlib
import json
from dataclasses import replace
from uuid import UUID, uuid4

import psycopg
import pytest
from mypy_boto3_s3 import S3Client

from eureka.agenda import AgendaInput, AgendaRequest, Replay, ReplayProposer
from eureka.agenda_host import AgendaHost
from eureka.dare.agenda_contracts import (
    AgendaAnswer,
    AgendaAudit,
    Direction,
    Discriminator,
    Explanation,
    ReplayOrigin,
)
from eureka.dare.domain.authority import Rejected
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
