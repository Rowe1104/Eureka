"""DEV-024. Authorized TC-12/32 read surfaces on PostgreSQL, with a real ARP enrollment."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from eureka.arp_evidence import StaffCredential
from eureka.arp_offline import create_offline_apps
from eureka.dare.arp_access import digest
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimDraft,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
)
from eureka.dare.postgres import _event
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_events import EventWorker
from eureka.research_reads import ResearchReads

from .authority_support import create, next_command
from .test_arp import CONTRACT, OBJECTS, ORIGIN, Participant, check
from .test_arp import anyio_backend as anyio_backend
from .test_arp import participant as participant
from .test_claims import _build_env, _seed_artifact
from .test_events import drain, projection


def credential(
    ctx: CommandContext,
    token: str,
    scopes: tuple[Scope, ...],
    budget_scopes: frozenset[UUID] | None = None,
) -> StaffCredential:
    return StaffCredential(
        ctx, digest(token), frozenset(scopes), datetime.now(UTC) + timedelta(hours=1), budget_scopes
    )


def test_research_event_cursor_resumes_and_reconciles_authorized_prefix(database: str) -> None:
    env = _build_env(database)
    ctx = env.staff_ctx
    secret, token, other_token = (uuid4().hex for _ in range(3))
    grants = tuple(credential(ctx, t, (Scope.RESEARCH_READ,)) for t in (token, other_token))
    reads = ResearchReads(database, ctx.project, secret, grants)
    draft = ClaimDraft(
        env.case.goal.id,
        uuid4(),
        "Hypothesis",
        "Prediction",
        "Synthetic study",
        "Alternative",
        "Discriminator",
        "Synthetic rationale",
        (env.source_new,),
    )

    def register(i: int) -> str:
        return str(
            env.claims.register_claim(
                next_command(ctx, 0),
                replace(draft, family_ref=uuid4(), statement=f"Synthetic hypothesis {i}"),
            )[1]
        )

    registered = [register(i) for i in range(23)]
    first = reads.browser_events(token, "")
    assert first["event_authorization"] == reads.browser_entry(token)["event_authorization"]
    assert len(first["items"]) == 20 and first["has_more"] and not first["reset"]
    # A response lost between pages can be fetched again while new events arrive.
    new_event = register(24)
    tail = reads.browser_events(token, first["cursor"])
    assert reads.browser_events(token, first["cursor"])["items"] == tail["items"]
    items = first["items"] + tail["items"]
    actual = [row["event_ref"] for row in items]
    assert list(dict.fromkeys(actual)) == actual
    assert all(
        set(row) == {"event_ref", "event_type", "occurred_at", "version_ref"} for row in items
    )
    assert [ref for ref in actual if ref in registered] == registered
    assert actual[-1] == new_event and not tail["has_more"] and not tail["reset"]

    other = create(database).ctx
    foreign = ResearchReads(
        database, other.project, secret, (credential(other, token, (Scope.RESEARCH_READ,)),)
    )
    empty = foreign.browser_events(token, "")
    assert empty["items"] == [] and empty["project_id"] != first["project_id"]
    for host, access, cursor in (
        (foreign, token, tail["cursor"]),
        (reads, other_token, tail["cursor"]),
        (reads, token, tail["cursor"] + "0"),
    ):
        with pytest.raises(Rejected, match="version_conflict"):
            host.browser_events(access, cursor)

    with psycopg.connect(database) as db:
        hidden = _seed_artifact(db, ctx.project, env.case.policy, "hidden")
        hidden_event = _event(
            db,
            ctx,
            event_type="Artifact.Validated",
            aggregate="artifact",
            entity=hidden,
            version=1,
            policy=env.case.policy,
            payload={"passed": True},
        )
    empty = reads.browser_events(token, tail["cursor"])
    assert empty["items"] == [] and empty["cursor"] == tail["cursor"] and not empty["reset"]

    # Fault input: a committed event with an occurrence time earlier than the accepted prefix.
    # This models a writer committing late, without modifying any recorded event.
    late = uuid4()
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO domain_event(id,project_id,aggregate_type,aggregate_id,aggregate_version,
                   event_type,occurred_at,correlation_id,actor_ref,policy_version,payload_ref,
                   payload_bytes,payload_sha256)
            SELECT %s,project_id,'artifact',%s,1,'Artifact.Validated',
                   occurred_at-interval '1 microsecond',correlation_id,actor_ref,policy_version,
                   %s,payload_bytes,payload_sha256 FROM domain_event WHERE id=%s""",
            (late, env.source_new, uuid4(), actual[0]),
        )
        assert reads.browser_events(token, tail["cursor"])["items"] == []
    replacement = reads.browser_events(token, tail["cursor"])
    assert replacement["reset"] and replacement["has_more"]
    remaining = reads.browser_events(token, replacement["cursor"])
    assert not remaining["reset"] and not remaining["has_more"]
    rebuilt = [row["event_ref"] for row in replacement["items"] + remaining["items"]]
    assert rebuilt == [str(late), *actual] and str(hidden_event) not in rebuilt

    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET row_version=row_version+1 WHERE id=%s", (ctx.grant,))
    with pytest.raises(Rejected, match="version_conflict"):
        reads.browser_events(token, remaining["cursor"])
    assert reads.browser_entry(token)["event_authorization"] != first["event_authorization"]
    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (ctx.grant,))
    with pytest.raises(Rejected, match="revoked"):
        reads.browser_events(token, remaining["cursor"])


def test_timeline_graph_coverage_invalidation(database: str) -> None:
    env = _build_env(database)
    ctx = env.staff_ctx
    token = uuid4().hex
    reads = ResearchReads(
        database, ctx.project, uuid4().hex, (credential(ctx, token, (Scope.RESEARCH_READ,)),)
    )
    project = ctx.project
    coverage = reads.query("coverage", project, token)
    assert {
        (r["subject_version"], r["window_key"], r["status"], r["observations"])
        for r in coverage["items"]
    } == {("build-1", "first", "planned", 0), ("build-1", "future", "planned", 0)}
    with psycopg.connect(database) as db:
        created, version = db.execute(
            """SELECT g.created_event,w.head_revision FROM research_goal g JOIN workflow w
               ON (w.project_id,w.id)=(g.project_id,g.workflow_id) WHERE g.id=%s""",
            (env.case.goal.id,),
        ).fetchall()[0]
    env.research.mark_window_due(
        next_command(env.case.ctx, version), env.case.goal.id, "object-A@build-1", "first", created
    )
    rows = reads.query("coverage", project, token)["items"]
    assert [(r["window_key"], r["task_family"]) for r in rows if r["status"] == "open"] == [
        ("first", "observe")
    ]
    with psycopg.connect(database) as db:
        db.execute(
            """INSERT INTO decision_template VALUES (%s,%s,false,'{}','{}',ARRAY['observe'],
            false,'material@1','store@1',%s,NULL)""",
            (project, env.case.template, env.case.policy),
        )
        intent = db.execute(
            "SELECT id FROM research_intent WHERE project_id=%s AND package->>'window_event' IS NOT NULL",
            (project,),
        ).fetchall()[0][0]
    decisions = PostgresDecisions(database)
    for revision, duplicate in enumerate((False, False, True)):
        decisions.record_observation(
            next_command(env.case.ctx, revision),
            intent,
            env.source_new,
            (),
            "coverage",
            "unknown",
            duplicate=duplicate,
        )
        cell = next(
            r
            for r in reads.query("coverage", project, token)["items"]
            if r["window_key"] == "first"
        )
        assert (cell["observations"], cell["status"]) == (
            (0, "open") if duplicate else (1, "observed")
        )
    item = env.claims.record_knowledge(
        next_command(ctx, 0),
        KnowledgeSpec(env.lead_residual, "residual signal", "pilot", (env.source_new,)),
    )
    analysis, _ = env.claims.record_analysis_version(
        next_command(ctx, 0),
        snapshot_ref=env.snapshot_ref,
        mode="formal",
        verdict="insufficient",
        source_refs=(env.source_new,),
        unit_ids=(),
        incomparable_count=2,
        summary="Missing version",
    )
    judgment = env.claims.append_judgment(
        next_command(ctx, 0),
        JudgmentSpec(
            claim_ref=env.lead_residual,
            analysis_ref=analysis,
            snapshot_ref=env.snapshot_ref,
            criteria_ref="criteria@1",
            source_refs=(env.source_new,),
            base_version=0,
            assessment=Assessment.INCONCLUSIVE,
            disposition=JudgmentDisposition.CONTINUE,
            analysis_mode=AnalysisMode.PREREGISTERED,
            reason="Unmatched configurations",
            alternative="Configuration changed",
            next_question="Repeat with matched versions",
            scope="pilot",
            independent_units=0,
            unit_definition_ref="pair@1",
            cost_units=2,
            missing_conditions=("model-version",),
        ),
    )
    history = reads.query("timeline", project, token, limit=100)
    fact = next(r for r in history["items"] if r["version_ref"] == str(judgment.judgment_ref))
    revision = next(
        r
        for r in history["items"]
        if r["entity_ref"] == str(env.lead_residual) and r["version"] == "2"
    )
    assert (revision["effective_denominator"], revision["planned_denominator"]) == (0, 2)
    assert (revision["analysis_ref"], revision["snapshot_ref"]) == (
        str(analysis),
        str(env.snapshot_ref),
    )
    assert (
        fact["assessment"],
        fact["effective_denominator"],
        fact["planned_denominator"],
        fact["missing_conditions"],
        fact["cost_units"],
    ) == ("inconclusive", 0, 2, ["model-version"], 2)
    assert str(env.case.hidden) not in str(history)
    assert any(
        r["version_ref"] == str(item.revision_ref)
        and r["summary"] == "residual signal"
        and r["retracted_at"] is None
        for r in history["items"]
    )
    graph = reads.query("evidence", project, token, limit=100)
    assert any(
        e["kind"] == "derived_from"
        and e["source_ref"] == str(item.revision_ref)
        and e["target_ref"] == str(env.source_new)
        for e in graph["items"]
    )
    assert any(e["kind"] == "competes" for e in graph["items"])
    page1 = reads.query("timeline", project, token, limit=1)
    page2 = reads.query("timeline", project, token, limit=1, cursor=page1["next_cursor"])
    assert page1["snapshot_ref"] == page2["snapshot_ref"] and page1["items"] != page2["items"]
    env.claims.retract_knowledge(next_command(ctx, 0), item.revision_ref, "source corrected")
    with pytest.raises(Rejected, match="version_conflict"):
        reads.query("timeline", project, token, cursor=page1["next_cursor"])
    rebuilt = reads.query("evidence", project, token, limit=100)
    assert any(
        e["source_ref"] == str(item.revision_ref) and e["retracted_at"] for e in rebuilt["items"]
    )
    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (ctx.grant,))
    with pytest.raises(Rejected, match="revoked"):
        reads.query("timeline", project, token, cursor=page1["next_cursor"])


@pytest.mark.anyio
async def test_operations_budget_snapshots(database: str, participant: Participant) -> None:
    p = participant
    ctx = p.trial.ctx
    token, other, reader, project_budget = (uuid4().hex for _ in range(4))
    budget_scope = uuid4()
    creds = (
        credential(ctx, token, (Scope.OPERATIONS_READ,), frozenset({budget_scope})),
        credential(ctx, other, (Scope.OPERATIONS_READ,), frozenset()),
        credential(ctx, reader, (Scope.RESEARCH_READ,)),
        credential(ctx, project_budget, (Scope.OPERATIONS_READ,), frozenset({ctx.project})),
    )
    key = uuid4().hex
    p.host.member = replace(
        p.host.member, allowed_scopes=("tasks:read", "tasks:work", "research:read")
    )
    p.consent["scopes"].append("research:read")
    reads = ResearchReads(database, ctx.project, key, creds, member=p.host.member)
    api, _ = create_offline_apps(p.host, CONTRACT, ORIGIN, OBJECTS, reads=reads)
    route = f"/v1/projects/{ctx.project}"
    with psycopg.connect(database) as db:
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,currency,precision_digits,window_ref,
                starts_at,ends_at,limit_units,spent,held,unknown_held)
                VALUES (%s,%s,'resource',%s,%s,%s,0,%s,'-infinity','infinity',30,7,6,2)""",
                [
                    (
                        ctx.project,
                        uuid4(),
                        budget_scope,
                        unit,
                        "USD" if unit == "cost" else None,
                        uuid4(),
                    )
                    for unit in ("actions", "seconds", "cost")
                    for _ in range(8)
                ],
            )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url=ORIGIN) as client:

        async def get(path: str, auth: str = token, cursor: str | None = None) -> httpx.Response:
            return await client.get(
                path,
                params={"cursor": cursor} if cursor else {},
                headers={"Authorization": "Bearer " + auth},
            )

        budget = route + "/budget-accounts"
        first = check(await get(budget), 200, "BudgetAccountPage")
        assert len(first["accounts"]) == 20 and first["next_cursor"]
        assert check(await get(budget, other), 200, "BudgetAccountPage")["accounts"] == []
        project_accounts = check(await get(budget, project_budget), 200, "BudgetAccountPage")[
            "accounts"
        ]
        assert {a["unit_ref"] for a in project_accounts} == {"actions", "seconds", "slot"}
        assert (
            check(await get(budget, other, first["next_cursor"]), 400, "Error")["code"]
            == "BAD_REQUEST"
        )
        assert check(await get(budget, reader), 403, "Error")["code"] == "SCOPE_DENIED"
        assert (
            check(await get(f"/v1/projects/{uuid4()}/operations"), 404, "Error")["code"]
            == "NOT_FOUND"
        )
        agent, _ = await p.join()
        visible = reads.query("timeline", ctx.project, agent, limit=1)
        with psycopg.connect(database) as db:
            private_source = _seed_artifact(db, ctx.project, p.host.member.policy, "restricted")
        unchanged = reads.query(
            "timeline", ctx.project, agent, limit=1, cursor=visible["next_cursor"]
        )
        assert (
            unchanged["total"] == visible["total"]
            and unchanged["snapshot_ref"] == visible["snapshot_ref"]
        )
        assert str(private_source) in str(reads.query("timeline", ctx.project, reader, limit=100))
        assert str(private_source) not in str(
            reads.query("timeline", ctx.project, agent, limit=100)
        )
        assert check(await get(budget, agent), 403, "Error")["code"] == "SCOPE_DENIED"
        with psycopg.connect(database) as db:
            db.execute("UPDATE budget_account SET spent=8 WHERE scope_ref=%s", (budget_scope,))
        tail = check(await get(budget, cursor=first["next_cursor"]), 200, "BudgetAccountPage")
        assert (tail["as_of"], tail["snapshot_ref"], tail["next_cursor"]) == (
            first["as_of"],
            first["snapshot_ref"],
            None,
        )
        accounts = first["accounts"] + tail["accounts"]
        assert len({a["account_ref"] for a in accounts}) == 24
        assert {a["unit_ref"] for a in accounts} == {"actions", "seconds", "cost"}
        assert all(
            (a["scope_ref"], a["spent"], a["held"], a["unknown_held"], a["limit"])
            == (str(budget_scope), 7, 6, 2, 30)
            for a in accounts
        )
        fresh = check(await get(budget), 200, "BudgetAccountPage")
        assert all(a["spent"] == 8 for a in fresh["accounts"])
        # A change in account scope invalidates a saved authorization partition before slicing it.
        with psycopg.connect(database) as db:
            moved = UUID(accounts[-1]["account_ref"])
            db.execute("UPDATE budget_account SET scope_ref=%s WHERE id=%s", (uuid4(), moved))
        assert (
            check(await get(budget, cursor=fresh["next_cursor"]), 400, "Error")["code"]
            == "BAD_REQUEST"
        )
        with psycopg.connect(database) as db:
            db.execute("UPDATE budget_account SET scope_ref=%s WHERE id=%s", (budget_scope, moved))
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE budget_read_snapshot SET expires_at=clock_timestamp() WHERE id=%s",
                (UUID(first["snapshot_ref"]),),
            )
        assert (
            check(await get(budget, cursor=first["next_cursor"]), 400, "Error")["code"]
            == "BAD_REQUEST"
        )
        # Create a real READY transition while the delivery worker is stopped.
        with psycopg.connect(database) as db:
            db.execute("UPDATE executor_profile SET online=true WHERE grant_id=%s", (ctx.grant,))
        PostgresDecisions(database).decide(next_command(ctx, 0))
        ops = route + "/operations"
        before = check(await get(ops), 200, "OperationsView")
        detail = reads.query("diagnostics", ctx.project, token, limit=100)["items"]
        assert any(
            r["kind"] == "decision"
            and r["detail"]["reason"] == "selected_by_policy"
            and r["detail"]["permit_state"] == "ISSUED"
            for r in detail
        )
        with pytest.raises(Rejected, match="scope_denied"):
            reads.query("diagnostics", ctx.project, agent)
        assert before["ready_count"] >= 1 and before["projection_ref"].startswith("task-events:0/")
        worker = EventWorker(database)
        drain(worker)
        after = check(await get(ops), 200, "OperationsView")
        consumed, total = after["projection_ref"].removeprefix("task-events:").split("/")
        assert int(consumed) == int(total) > 0 and after["ready_count"] == before["ready_count"]
        namespace = uuid4()
        worker.rebuild(ctx.project, namespace)
        drain(worker)
        with psycopg.connect(database) as db:
            assert projection(db, ctx.project, "projection:" + namespace.hex) == projection(
                db, ctx.project, "domain"
            )
        assert (
            check(await get(ops), 200, "OperationsView")["projection_ref"]
            == after["projection_ref"]
        )
        offered = check(await get("/v1/tasks", agent), 200, "TaskPage")["items"][0]
        lease = check(
            await p.post(
                f"/v1/tasks/{offered['task_id']}/claim",
                agent,
                {
                    "expected_version": offered["row_version"],
                    "policy_version": offered["policy_version"],
                },
            ),
            201,
            "Lease",
        )
        run_rows = [
            r["detail"]
            for r in reads.query("diagnostics", ctx.project, project_budget, limit=100)["items"]
            if r["kind"] == "run_account" and r["ref"] == lease["binding"]["run_id"]
        ]
        assert {r["unit_ref"] for r in run_rows} == {"actions", "seconds", "slot"}
        assert all(
            r["reserved"] == r["held"] > 0 and r["spent"] == r["unknown_held"] == 0
            for r in run_rows
        )
        assert all(
            r["kind"] != "run_account"
            for r in reads.query("diagnostics", ctx.project, token, limit=100)["items"]
        )
        with psycopg.connect(database) as db:
            db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (ctx.grant,))
        assert (
            check(await get(budget, cursor=fresh["next_cursor"]), 403, "Error")["code"] == "REVOKED"
        )
