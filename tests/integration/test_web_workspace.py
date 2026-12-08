"""Browser presentation calls against real private credentials and PostgreSQL projections."""

import json
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import FastAPI

from eureka.arp_evidence import OfflineEvidence, StaffCredential
from eureka.dare.arp import OfflineARP, PreparedObjects
from eureka.dare.arp_access import Enrollment, Fields, digest
from eureka.dare.display import Observatory
from eureka.dare.domain.authority import CommandContext, Consent, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimDraft,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
)
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_strategies import PostgresStrategies
from eureka.governance import Governance
from eureka.research_reads import ResearchReads
from eureka.web_workspace import BrowserIdentity, create_workspace

from .authority_support import actor, create, next_command
from .test_arp import OfflineLedger, Participant, check
from .test_arp import anyio_backend as anyio_backend
from .test_arp import participant as participant
from .test_claims import _seed_artifact
from .test_confirmation import run_confirmation
from .test_decisions import trial
from .test_research import setup_case
from .test_research_reads import credential
from .test_strategy_versioning import grant


@dataclass
class WebCase:
    app: FastAPI
    codes: dict[str, str]
    refs: dict[str, str]

    async def call(self, who: str, view: str, status: int = 200, **params: object) -> Fields:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://fixture"
        ) as client:
            r = await client.post(
                "/workspace",
                headers={"Authorization": "Bearer " + self.codes.get(who, "invalid")},
                json={"view": view, **params},
            )
            assert r.status_code == status, r.text
            assert r.headers["cache-control"] == "no-store"
            result: Fields = r.json()
            return result

    async def display(self, view: str, status: int = 200, **query: str) -> Fields:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://fixture"
        ) as client:
            response = await client.get("/display", params={"view": view, **query})
        assert response.status_code == status, response.text
        assert response.headers["cache-control"] == "no-store"
        result: Fields = response.json()
        return result


def compose_case(
    database: str,
    host: OfflineARP,
    creds: tuple[StaffCredential, ...],
    tokens: dict[str, str],
    refs: dict[str, str],
    synthetic_preview: bool = False,
) -> WebCase:
    project = host.member.owner.project
    key = secrets.token_hex(32)
    codes = {name: secrets.token_urlsafe() for name in tokens}
    reads = ResearchReads(database, project, key, creds, member=host.member)
    evidence = OfflineEvidence(database, project, key, creds, member=host.member)
    app = create_workspace(
        reads,
        host,
        evidence,
        Governance(database, project, key, creds),
        tuple(BrowserIdentity(name, digest(codes[name]), token) for name, token in tokens.items()),
        synthetic_preview=synthetic_preview,
        observatory=Observatory(database),
    )
    return WebCase(app, codes, refs)


@pytest.mark.anyio
async def test_observatory_projects_only_closed_fields_and_tracks_accepted_activity(
    database: str, participant: Participant
) -> None:
    p = participant
    p.host.record_activity = True
    project = p.trial.ctx.project
    case = compose_case(database, p.host, (), {}, {})
    initial = (await case.display("live"))["agents"]
    assert initial == dict(registered=0, online=0, working=0, expired=0, disconnected=0)
    token, grant_ref = await p.join()
    PostgresDecisions(database).decide(next_command(p.trial.ctx, 0))
    assert (await case.display("agents"))["agents"]["registered"] == 1
    unrelated = create(database)
    tasks = check(
        await p.client.get("/v1/tasks", headers={"Authorization": "Bearer " + token}),
        200,
        "TaskPage",
    )["items"]
    assert (await case.display("live"))["agents"]["online"] == 1
    task = tasks[0]
    lease = check(
        await p.post(
            "/v1/tasks/" + task["task_id"] + "/claim",
            token,
            {"expected_version": task["row_version"], "policy_version": task["policy_version"]},
        ),
        201,
        "Lease",
    )
    check(
        await p.post(
            "/v1/leases/" + lease["binding"]["lease_id"] + "/heartbeat",
            token,
            lease["binding"],
            proof=lease["lease_token"],
        ),
        200,
        "Lease",
    )
    current = await case.display("live")
    assert current["agents"]["working"] == 1
    assert {"Task.Ready", "Task.Started"} <= {row["kind"] for row in current["items"]}
    process = current["process"]
    graph_task = next(node for node in process["nodes"] if node["ref"] == task["task_id"])
    assert graph_task["agents"] == 1 and graph_task["state"] == "running"
    keys = {node["key"] for node in process["nodes"]}
    assert len(keys) == len(process["nodes"])
    assert any(
        edge["target"] == graph_task["key"] and edge["kind"] == "compiled_task"
        for edge in process["edges"]
    )
    assert all(
        edge["source"] in keys
        and edge["target"] in keys
        and edge["relation"] in ("reference", "causation")
        for edge in process["edges"]
    )
    assert all(
        value not in json.dumps(process) for value in (grant_ref, token, lease["lease_token"])
    )
    allowed = {
        "ref",
        "kind",
        "state",
        "at",
        "revision",
        "related_ref",
        "related_view",
        "goal_ref",
        "result",
        "details",
        "links",
    }
    for view in (
        "projects",
        "goals",
        "foundation",
        "receipts",
        "timeline",
        "events",
        "decisions",
        "rounds",
        "evidence",
        "coverage",
        "knowledge",
        "tasks",
        "operations",
        "diagnostics",
        "budget",
        "executors",
        "publications",
        "methods",
        "agents",
    ):
        snapshot = await case.display(view)
        assert snapshot["project_ref"] == str(project)
        assert all(row.keys() == allowed for row in snapshot["items"])
        encoded = json.dumps(snapshot)
        assert all(
            value not in encoded
            for value in (token, grant_ref, lease["lease_token"], str(unrelated.ctx.project))
        )
    await case.display("tasks", 404, ref=str(uuid4()))
    await case.display("live", 400, project=str(unrelated.ctx.project))
    await case.display("live", 400, view_ref="raw")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=case.app), base_url="http://fixture"
    ) as client:
        assert (await client.post("/display", json={"view": "publish"})).status_code == 405
        assert (await client.post("/workspace", json={"view": "publish"})).status_code == 401
        assert (await client.get("/display?view=live&view=agents")).status_code == 400
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE arp_consent SET last_activity_at=clock_timestamp()-interval '31 seconds'
               WHERE id=%s""",
            (grant_ref,),
        )
    assert (await case.display("live"))["agents"]["expired"] == 1
    assert not any(node["agents"] for node in (await case.display("live"))["process"]["nodes"])
    with psycopg.connect(database) as db:
        db.execute("UPDATE arp_consent SET last_activity_at=last_activity_at-interval '61 seconds'")
    assert (await case.display("live"))["agents"]["disconnected"] == 1
    check(
        await p.client.get("/v1/tasks", headers={"Authorization": "Bearer " + token}),
        200,
        "TaskPage",
    )
    assert (await case.display("live"))["agents"]["working"] == 1


def test_observatory_graph_links_the_recorded_observation_trigger(database: str) -> None:
    case = setup_case(database)
    research = PostgresResearch(database)
    goal = case.goal
    cell = goal.coverage[0]
    created = research.create_goal(next_command(case.ctx, 0), goal)
    due = research.mark_window_due(
        next_command(case.ctx, 1), goal.id, cell.subject_config, cell.window, created
    )
    with psycopg.connect(database) as db:
        assert db.execute(
            """SELECT event_type,causation_id FROM domain_event WHERE (project_id,id)=(%s,%s)""",
            (case.ctx.project, due),
        ).fetchone() == ("ObservationWindow.Due", created)
        db.execute(
            """INSERT INTO decision_template VALUES (%s,%s,false,'{}','{}',ARRAY['observe'],
            false,'material@1','store@1',%s,NULL)""",
            (case.ctx.project, case.template, case.policy),
        )
        intent = db.execute(
            "SELECT id FROM research_intent WHERE project_id=%s AND package->>'window_event'=%s",
            (case.ctx.project, str(due)),
        ).fetchall()[0][0]
    display = Observatory(database)
    result = display.read(case.ctx.project, "live", None, goal.id, 0)
    nodes = {row["ref"]: row for row in result["process"]["nodes"]}
    assert nodes[due]["kind"] == "observation_window"
    assert (
        dict(
            source=str(goal.id),
            target=str(due),
            kind="event_cause",
            relation="causation",
            evidence_ref=due,
        )
        in result["process"]["edges"]
    )
    decisions = PostgresDecisions(database)
    for revision, duplicate in enumerate((False, False, True)):
        decisions.record_observation(
            next_command(case.ctx, revision),
            intent,
            cell.source,
            (),
            "coverage",
            "unknown",
            duplicate=duplicate,
        )
        expected = (0, "waiting") if duplicate else (1, "observed")
        coverage = display.read(case.ctx.project, "coverage", due, None, 0)["items"][0]
        graph = display.read(case.ctx.project, "live", None, goal.id, 0)["process"]
        window = next(node for node in graph["nodes"] if node["ref"] == due)
        assert (coverage["details"]["observations"], coverage["state"]) == expected
        assert (window["details"]["observations"], window["state"]) == expected


@pytest.fixture
async def research_case(database: str, participant: Participant) -> WebCase:
    p = participant
    ctx = p.trial.ctx
    p.host.member = replace(
        p.host.member, allowed_scopes=("tasks:read", "tasks:work", "research:read")
    )
    p.consent["scopes"].append("research:read")
    agent, _ = await p.join()
    PostgresDecisions(database).decide(next_command(ctx, 0))
    staff = secrets.token_urlsafe()
    empty = secrets.token_urlsafe()
    budget_scope = uuid4()
    with psycopg.connect(database) as db:
        private = _seed_artifact(db, ctx.project, p.host.member.policy, "restricted")
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,currency,precision_digits,window_ref,
                starts_at,ends_at,limit_units,spent,held,unknown_held)
                VALUES (%s,%s,'resource',%s,%s,%s,0,%s,'-infinity','infinity',9007199254740993,7,6,2)""",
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
    return compose_case(
        database,
        p.host,
        (
            credential(
                ctx, staff, (Scope.OPERATIONS_READ, Scope.RESEARCH_READ), frozenset({budget_scope})
            ),
            credential(ctx, empty, (Scope.OPERATIONS_READ,), frozenset()),
        ),
        {"participant": agent, "operator": staff, "scoped-operator": empty},
        {"restricted": str(private), "grant": str(ctx.grant)},
    )


@pytest.mark.anyio
async def test_research_workspace(research_case: WebCase, database: str) -> None:
    case = research_case
    await case.call("unknown", "entry", 401)
    assert (await case.call("operator", "entry"))["identity"] == "operator"
    assert (await case.call("operator", "entry"))["can_read_goals"] is True
    assert (await case.call("operator", "entry"))["can_read_methods"] is True
    assert (await case.call("participant", "entry"))["can_read_methods"] is False
    assert (await case.call("operator", "entry"))["can_read_tasks"] is False
    assert (await case.call("participant", "entry"))["can_review"] is False
    assert (await case.call("operator", "entry"))["can_publish"] is False
    participant_page = await case.call("participant", "timeline")
    operations_page = await case.call("operator", "timeline")
    assert case.refs["restricted"] not in str(participant_page)
    assert operations_page["total"] > participant_page["total"]
    assert (await case.call("participant", "evidence"))["items"]
    assert (await case.call("participant", "coverage"))["items"]
    await case.call("participant", "operations", 403)
    await case.call("participant", "goals", 403)
    await case.call("participant", "decisions", 403)
    await case.call("scoped-operator", "decisions", 403)
    await case.call("participant", "methods", 403)
    await case.call("scoped-operator", "methods", 403)
    await case.call("unknown", "events", 401)
    await case.call("participant", "events", 403)
    await case.call("scoped-operator", "events", 403)
    await case.call("operator", "events", 400, project_id=str(uuid4()))
    events = await case.call("operator", "events")
    assert (await case.call("operator", "entry"))["event_authorization"] == events[
        "event_authorization"
    ]
    goals = (await case.call("operator", "goals"))["items"]
    assert goals
    goal = goals[0]
    anonymous_goal = (await case.display("goals", ref=goal["goal_id"]))["items"][0]
    assert anonymous_goal["details"]["question"] == goal["question"]
    await case.call("operator", "decisions", 400, project_id=str(uuid4()))
    await case.call("participant", "budget", 403)
    await case.call("participant", "record", 404, ref=case.refs["restricted"])
    assert (await case.call("operator", "record", ref=case.refs["restricted"]))["ref"] == case.refs[
        "restricted"
    ]
    assert (await case.call("operator", "operations"))["ready_count"] > 0
    assert (await case.call("operator", "diagnostics"))["items"]
    first = await case.call("operator", "budget")
    tail = await case.call("operator", "budget", cursor=first["next_cursor"])
    assert first["snapshot_ref"] == tail["snapshot_ref"]
    accounts = first["accounts"] + tail["accounts"]
    assert len({a["account_ref"] for a in accounts}) == 24
    assert {a["unit_ref"] for a in accounts} == {"actions", "seconds", "cost"}
    assert {(a["limit"], a["spent"], a["held"], a["unknown_held"]) for a in accounts} == {
        ("9007199254740993", 7, 6, 2)
    }
    anonymous_budget = (await case.display("budget", ref=accounts[0]["account_ref"]))["items"][0]
    balance = anonymous_budget["details"]
    assert (balance["limit"], balance["spent"], balance["held"], balance["unknown_held"]) == (
        "9007199254740993",
        "7",
        "6",
        "2",
    )
    assert balance["available"] == "9007199254740980" and "scope_ref" not in balance
    assert (await case.call("scoped-operator", "entry"))["landing"] == "operations"
    assert (await case.call("scoped-operator", "budget"))["accounts"] == []
    await case.call("scoped-operator", "budget", 400, cursor=first["next_cursor"])
    task = (await case.call("participant", "tasks"))["items"][0]
    anonymous_task = (await case.display("tasks", ref=task["task_id"]))["items"][0]
    assert anonymous_task["details"]["question"] == task["question"]
    assert anonymous_task["state"] == task["state"].lower()
    detail = await case.call("participant", "task", ref=task["task_id"])
    assert (detail["task_id"], detail["question"], detail["row_version"]) == (
        task["task_id"],
        task["question"],
        task["row_version"],
    )
    await case.call("operator", "entry", 400, project_id=str(uuid4()))
    with psycopg.connect(database) as db:
        assert (
            db.execute(
                "UPDATE arp_token SET expires_at = clock_timestamp() WHERE kind = 'agent'"
            ).rowcount
            == 1
        )
    await case.call("participant", "entry", 401)
    await case.call("participant", "timeline", 401)
    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (case.refs["grant"],))
    await case.call("operator", "entry", 403)
    await case.call("operator", "decisions", 403)
    await case.call("operator", "budget", 403, cursor=first["next_cursor"])
    await case.call("operator", "methods", 403)
    await case.call("operator", "events", 403, cursor=events["cursor"])


@pytest.mark.anyio
async def test_observatory_knowledge_text_and_stable_history(
    database: str, participant: Participant
) -> None:
    case = compose_case(database, participant.host, (), {}, {})
    ctx = participant.trial.ctx
    with psycopg.connect(database) as db:
        row = db.execute(
            "SELECT goal_id,source_id FROM planned_window WHERE project_id=%s LIMIT 1",
            (ctx.project,),
        ).fetchone()
        assert row is not None
        goal, source = row
    claims = PostgresClaims(database)
    claim, _ = claims.register_claim(
        next_command(ctx, 0),
        ClaimDraft(
            goal,
            uuid4(),
            "The synthetic count changes with input size",
            "Output count changes",
            "Synthetic counter",
            "Constant count",
            "Vary input size",
            "Calibration observation",
            (source,),
        ),
    )
    summary = "Synthetic counter: repeated observations use the same input scope."
    first = claims.record_knowledge(
        next_command(ctx, 0), KnowledgeSpec(claim, summary, "Visible counter inputs", (source,))
    )
    canary = "api_key=OBSERVATORY_PROTECTED_CANARY"
    second = claims.record_knowledge(
        next_command(ctx, 0),
        KnowledgeSpec(
            claim,
            "Revised counter calibration",
            canary,
            (source,),
            knowledge_id=first.knowledge_id,
            expected_rev=1,
        ),
    )
    history = (await case.display("knowledge"))["items"]
    assert {row["ref"] for row in history} >= {str(first.revision_ref), str(second.revision_ref)}
    item = (await case.display("knowledge", ref=str(first.revision_ref)))["items"][0]
    assert item["details"]["summary"] == summary
    assert item["details"]["scope"] == "Visible counter inputs"
    assert any(link["view"] == "evidence" for link in item["links"])
    assert "OBSERVATORY_PROTECTED_CANARY" not in json.dumps(history)
    protected = (await case.display("knowledge", ref=str(second.revision_ref)))["items"][0]
    assert "scope" not in protected["details"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "view,ref_field", [("timeline", "version_ref"), ("evidence", "source_ref")]
)
async def test_research_workspace_revisits_current_snapshot(
    research_case: WebCase, database: str, view: str, ref_field: str
) -> None:
    case = research_case
    with psycopg.connect(database) as db:
        project, policy = db.execute("SELECT id,policy_id FROM project").fetchall()[0]
        for _ in range(42):
            _seed_artifact(db, project, policy)

    first = await case.call("operator", view)
    middle = await case.call("operator", view, cursor=first["next_cursor"])
    last = await case.call("operator", view, cursor=middle["next_cursor"])
    pages = [first, middle, last]
    assert {p["snapshot_ref"] for p in pages} == {first["snapshot_ref"]}
    assert [len(p["items"]) for p in pages[:2]] == [20, 20]
    assert 0 < len(last["items"]) < 20 and "next_cursor" not in last
    row = middle["items"][0]
    exact = await case.call("operator", "record", ref=row[ref_field])
    assert (exact["ref"], exact["version"]) == (row[ref_field], row["version"])
    for cursor, expected in [(first["next_cursor"], middle), ("", first)]:
        visited = await case.call("operator", view, cursor=cursor)
        assert visited["items"] == expected["items"]
        assert visited["snapshot_ref"] == expected["snapshot_ref"]
    await case.call("participant", view, 409, cursor=first["next_cursor"])

    with psycopg.connect(database) as db:
        _seed_artifact(db, project, policy, "restricted")
    assert (await case.call("operator", view))["snapshot_ref"] != first["snapshot_ref"]
    await case.call("operator", view, 409, cursor=first["next_cursor"])
    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (case.refs["grant"],))
    await case.call("operator", view, 403, cursor=first["next_cursor"])
    await case.call("operator", "record", 403, ref=row[ref_field])


@pytest.mark.anyio
async def test_decision_round_comparison(
    research_case: WebCase, participant: Participant, database: str
) -> None:
    case, t = research_case, participant.trial
    decisions = PostgresDecisions(database)
    first = await case.call("operator", "decision_rounds")
    assert first["total"] == len(first["items"]) == 1
    old = first["items"][0]
    old_ref = old["decision_ref"]
    assert (old["strategy_ref"], old["strategy_version"], old["ranker"]) == (
        str(t.policy),
        1,
        "score@1",
    )
    await case.call("participant", "decision_rounds", 403, ref=old_ref)
    await case.call("scoped-operator", "decision_rounds", 403)
    await case.call("operator", "decision_rounds", 400, ref=old_ref, cursor="unexpected")

    strategies = PostgresStrategies(database)
    proposer = grant(database, t.ctx, Scope.ADMIN)
    reviewer = grant(database, t.ctx, Scope.ADMIN)
    new_strategy = strategies.propose(next_command(proposer, 0), "cost-aware@1")
    strategies.evaluate(next_command(proposer, 0), new_strategy)
    strategies.review(next_command(reviewer, 0), new_strategy, "pass")
    strategies.activate(next_command(t.ctx, 0), new_strategy, "Synthetic strategy comparison")
    target = t.ids["p2"]
    with psycopg.connect(database) as db:
        basis = _seed_artifact(db, t.ctx.project, t.research.policy)
    decisions.record_observation(
        next_command(t.ctx, 0), target, basis, ("retained", "gone"), "independent", "confirmation"
    )
    decisions.decide(next_command(t.ctx, 1))
    listing = await case.call("operator", "decision_rounds")
    head, previous = listing["items"]
    assert previous == old
    assert (head["strategy_ref"], head["strategy_version"], head["ranker"]) == (
        str(new_strategy),
        2,
        "cost-aware@1",
    )
    expected_ids = set(map(str, t.ids.values()))
    recorded = []
    for summary in (old, head):
        detail = await case.call("operator", "decision_rounds", ref=summary["decision_ref"])
        assert all(detail[key] == field for key, field in summary.items())
        exact = await case.call("operator", "methods", kind="strategy", ref=detail["strategy_ref"])
        assert (exact["version_ref"], exact["version"], exact["label"]) == (
            detail["strategy_ref"],
            detail["strategy_version"],
            detail["ranker"],
        )
        oracle = decisions.replay(t.ctx, UUID(detail["decision_ref"]))
        candidates = {candidate["intent_ref"]: candidate for candidate in detail["candidates"]}
        assert set(candidates) == expected_ids
        assert detail["cost_unit"] == "actions"
        for intent, row in candidates.items():
            actual = oracle["intents"][intent]
            assert (row["outcome"], row["reason"], row["score"], row["score_parts"]) == (
                actual["outcome"],
                actual["reason_code"],
                actual["score"],
                actual["score_parts"],
            )
            assert row["estimated_cost"] == 1
        recorded.append(candidates)
    assert recorded[0][str(target)]["score"] != recorded[1][str(target)]["score"]
    visible_round = await case.display("rounds", ref=head["decision_ref"])
    assert len(visible_round["items"][0]["details"]["comparisons"]) == 2
    assert head["decision_ref"] in {
        node["ref"] for node in (await case.display("live"))["process"]["nodes"]
    }

    foreign = trial(database, (1,))
    decisions.decide(next_command(foreign.ctx, 0))
    foreign_ref = decisions.trace(foreign.ctx, foreign.proposal)["decision_ref"]
    await case.call("operator", "decision_rounds", 404, ref=foreign_ref)
    await case.call("operator", "methods", 404, ref=str(foreign.policy), kind="strategy")
    assert (await case.call("operator", "decision_rounds"))["items"] == listing["items"]

    # Visibility fault in the isolated fixture. The affected observation did not
    # participate in the older round, whose comparison must still be readable.
    with psycopg.connect(database) as db:
        db.execute("UPDATE entity_version SET visibility='hidden' WHERE id=%s", (basis,))
    await case.display("rounds", 404, ref=head["decision_ref"])
    anonymous = await case.display("rounds", ref=old_ref)
    assert len(anonymous["items"][0]["details"]["comparisons"]) == 2
    graph = (await case.display("live"))["process"]
    assert head["decision_ref"] not in json.dumps(graph)
    assert str(basis) not in json.dumps(graph)
    assert old_ref in {node["ref"] for node in graph["nodes"]}
    candidate = await case.display("decisions", ref=str(target))
    assert head["decision_ref"] not in json.dumps(candidate)
    detail = await case.call("operator", "decision_rounds", ref=head["decision_ref"])
    assert detail["candidates"] == [recorded[1][str(t.ids["p1"])]]
    assert str(target) not in json.dumps(detail)
    assert str(basis) not in json.dumps(detail)
    assert "winner" not in detail and "total" not in detail
    detail = await case.call("operator", "decision_rounds", ref=old_ref)
    assert {row["intent_ref"] for row in detail["candidates"]} == expected_ids
    # The proposal's stored visibility has not changed. Its presentation must
    # still follow the current visibility of the material it was derived from.
    proposal = str(t.proposal)
    for view in ("evidence", "timeline"):
        assert (await case.display(view, ref=proposal))["items"][0]["details"]["summary"]
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE entity_version SET visibility='hidden' WHERE id=%s", (t.research.source,)
        )
    for view in ("evidence", "timeline"):
        await case.display(view, 404, ref=proposal)
        assert proposal not in json.dumps(await case.display(view))
    await case.display("decisions", 404, ref=str(target))
    assert proposal not in json.dumps((await case.display("live"))["process"])
    with psycopg.connect(database) as db:
        db.execute("UPDATE entity_version SET visibility='hidden' WHERE id=%s", (t.proposal,))
    assert (await case.call("operator", "decision_rounds"))["total"] == 0
    await case.call("operator", "decision_rounds", 404, ref=head["decision_ref"])

    with psycopg.connect(database) as db:
        db.execute("UPDATE grant_record SET pending=true WHERE id=%s", (t.ctx.grant,))
    await case.call("operator", "decision_rounds", 403)
    await case.call("operator", "decision_rounds", 403, ref=old_ref)
    await case.call("operator", "methods", 403, kind="strategy", ref=old["strategy_ref"])


@pytest.mark.anyio
async def test_round_with_missing_historical_fields(research_case: WebCase, database: str) -> None:
    case = research_case
    summary = (await case.call("operator", "decision_rounds"))["items"][0]
    ref = summary["decision_ref"]
    with psycopg.connect(database) as db:
        # Simulate missing optional fields in an isolated copy of a stored round.
        db.execute(
            """UPDATE decision_round SET snapshot = (snapshot - 'primary_unit') ||
                jsonb_build_object('candidates',(SELECT jsonb_agg(c - 'cost' - 'lane')
                    FROM jsonb_array_elements(snapshot->'candidates') c)),
                result = result - 'intents' WHERE id=%s""",
            (ref,),
        )
    detail = await case.call("operator", "decision_rounds", ref=ref)
    assert detail["ranker"] == "score@1" and detail["cost_unit"] is None
    assert len(detail["candidates"]) == 2
    for row in detail["candidates"]:
        assert row["question"] and row["task_type"]
        assert all(
            row[key] is None
            for key in ("lane", "estimated_cost", "outcome", "reason", "score", "score_parts")
        )


@pytest.mark.anyio
async def test_method_catalog_is_project_local(research_case: WebCase, database: str) -> None:
    case = research_case
    local_project = (await case.call("operator", "entry"))["project_id"]
    other = create(database)
    with psycopg.connect(database) as db:
        local_strategy = db.execute(
            "SELECT id FROM decision_policy WHERE project_id=%s", (local_project,)
        ).fetchall()[0][0]
        foreign_ref = uuid4()
        db.execute(
            """INSERT INTO confirmation_protocol
            SELECT id,%s,policy_id,'{"protocol":"foreign@1"}'::jsonb,%s FROM project WHERE id=%s""",
            (foreign_ref, "a" * 64, other.ctx.project),
        )
    await case.call("operator", "methods", 404, kind="confirmation_protocol", ref=str(foreign_ref))
    await case.call("operator", "methods", 400, kind="strategy")
    await case.call("operator", "methods", 400, ref=str(local_strategy))
    await case.call("operator", "methods", 404, kind="configured_method", ref=str(local_strategy))
    detail = await case.call("operator", "methods", kind="strategy", ref=str(local_strategy))
    assert (detail["state"], detail["trials"], detail["history"]) == ("active", [], [])
    assert str(foreign_ref) not in str(await case.call("operator", "methods"))


@pytest.fixture
def governance_case(database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebCase:
    run_confirmation(database, "reclaim", monkeypatch)
    with psycopg.connect(database) as db:
        project, author, grant = db.execute(
            "SELECT project_id,actor_id,grant_id FROM audit WHERE operation='create_project'"
        ).fetchall()[0]
        analysis, snapshot = db.execute(
            "SELECT id,snapshot_id FROM confirmation_analysis WHERE mode='formal'"
        ).fetchall()[0]
        claim = db.execute(
            "SELECT id FROM claim_head WHERE visibility='public' LIMIT 1"
        ).fetchall()[0][0]
        policy = db.execute("SELECT policy_id FROM project WHERE id=%s", (project,)).fetchall()[0][
            0
        ]
    ctx = CommandContext(project, author, grant, 1, 0, 0, 0, uuid4(), uuid4())
    claims = PostgresClaims(database)
    spec = JudgmentSpec(
        claim,
        analysis,
        snapshot,
        "paired@1",
        (analysis,),
        0,
        Assessment.INCONCLUSIVE,
        JudgmentDisposition.CONTINUE,
        AnalysisMode.PREREGISTERED,
        "synthetic restricted reason",
        "shared scorer",
        "repeat",
        "pilot",
        1,
        "pair@1",
        2,
        (),
    )
    judgment = claims.append_judgment(next_command(ctx, 0), spec).judgment_ref
    scopes = tuple(Scope)
    tokens: dict[str, str] = {}
    creds = []
    for name in ("reviewer", "approver", "service"):
        subject = actor(database, governance=True)
        consent = Consent(uuid4(), subject, 1, scopes, datetime.now(UTC) + timedelta(hours=1))
        claims.issue_grant(next_command(ctx, 0), consent)
        if name != "service":
            with psycopg.connect(database) as db:
                db.execute(
                    "INSERT INTO publication_human VALUES (%s,%s,%s)",
                    (project, subject, consent.id),
                )
        tokens[name] = secrets.token_urlsafe()
        creds.append(
            credential(replace(ctx, actor=subject, grant=consent.id), tokens[name], scopes)
        )
    member = Enrollment(
        ctx, digest(secrets.token_urlsafe()), uuid4(), policy, {}, (), "s", "d", uuid4(), {}, ()
    )
    host = OfflineARP(
        database,
        member,
        PreparedObjects(),
        OfflineLedger(tmp_path),
        secrets.token_hex(32),
        frozenset(),
    )
    return compose_case(database, host, tuple(creds), tokens, {"judgment": str(judgment)})


@pytest.mark.anyio
async def test_governance_workspace(governance_case: WebCase) -> None:
    case = governance_case
    assert (await case.call("reviewer", "entry"))["can_review"] is True
    assert (await case.call("approver", "entry"))["can_publish"] is True
    ref = case.refs["judgment"]
    pending = (await case.display("publications", ref=ref))["items"][0]
    assert pending["state"] == "pending_review" and pending["result"] is None
    preview = await case.call("reviewer", "preview", ref=ref)
    assert "synthetic restricted reason" not in str(preview)
    body = dict(ref=ref, projection=preview["public_projection_ref"], reason="synthetic review")
    review = await case.call("reviewer", "review", **body, decision="approve", key=str(uuid4()))
    pub = {**body, "review": review["review_ref"], "key": str(uuid4())}
    await case.call("service", "publish", 403, **pub)
    await case.call("reviewer", "publish", 409, **pub)
    result = await case.call("approver", "publish", **pub)
    assert result["judgment_ref"] == ref and result["publication_ref"]
    assert await case.call("approver", "publish", **pub) == result
    released = (await case.display("publications", ref=ref))["items"][0]
    assert released["state"] == "published" and released["result"] == "inconclusive"
    assert "synthetic restricted reason" not in str(released)
    assert result["publication_ref"] not in str(released)


@pytest.mark.anyio
async def test_preview_entry_checks_current_grant_and_hides_writes(
    database: str, participant: Participant
) -> None:
    operator = secrets.token_urlsafe()
    token, _ = await participant.join()
    case = compose_case(
        database,
        participant.host,
        (credential(participant.trial.ctx, operator, (Scope.OPERATIONS_READ,), frozenset()),),
        {"operator": operator, "agent": token},
        {},
        synthetic_preview=True,
    )
    await case.call("foreign", "entry", 401)
    assert "preview" not in await case.call("agent", "entry")
    entry = await case.call("operator", "entry")
    assert "preview" not in entry
    assert entry["data_type"] == "synthetic"
    assert not entry["can_manage_executors"] and not entry["can_publish"]
    await case.call("operator", "publish", 403, ref=str(uuid4()))
