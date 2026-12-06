"""Browser presentation calls against real private credentials and PostgreSQL projections."""

import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi import FastAPI

from eureka.arp_evidence import OfflineEvidence, StaffCredential
from eureka.dare.arp import OfflineARP, PreparedObjects
from eureka.dare.arp_access import Enrollment, Fields, digest
from eureka.dare.domain.authority import CommandContext, Consent, Scope
from eureka.dare.domain.claims import AnalysisMode, Assessment, JudgmentDisposition, JudgmentSpec
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.governance import Governance
from eureka.research_reads import ResearchReads
from eureka.web_workspace import BrowserIdentity, create_workspace

from .authority_support import actor, create, next_command
from .test_arp import OfflineLedger, Participant
from .test_arp import anyio_backend as anyio_backend
from .test_arp import participant as participant
from .test_claims import _seed_artifact
from .test_confirmation import run_confirmation
from .test_research_reads import credential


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


def compose_case(
    database: str,
    host: OfflineARP,
    creds: tuple[StaffCredential, ...],
    tokens: dict[str, str],
    refs: dict[str, str],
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
    )
    return WebCase(app, codes, refs)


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
    assert (await case.call("operator", "goals"))["items"]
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
    assert (await case.call("scoped-operator", "entry"))["landing"] == "operations"
    assert (await case.call("scoped-operator", "budget"))["accounts"] == []
    await case.call("scoped-operator", "budget", 400, cursor=first["next_cursor"])
    task = (await case.call("participant", "tasks"))["items"][0]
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
