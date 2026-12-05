"""TC-11/34. Staff HTTP, two real paired runs, private human decisions and denial recovery."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from eureka.arp_evidence import OfflineEvidence
from eureka.arp_offline import create_offline_apps
from eureka.dare.arp import Call, OfflineARP, PreparedObjects
from eureka.dare.arp_access import Enrollment, Fields, digest, issue_token
from eureka.dare.domain.authority import CommandContext, Consent, Rejected, Scope, VerifiedReceipt
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
)
from eureka.dare.domain.research import Step
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_methods import PostgresMethods
from eureka.dare.postgres_publications import PostgresPublications
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_strategies import PostgresStrategies
from eureka.governance import Governance
from eureka.research_reads import ResearchReads

from .authority_support import actor, next_command, wait_for_block
from .test_arp import CONTRACT, OBJECTS, ORIGIN, OfflineLedger
from .test_claims import _build_env, check_arp
from .test_confirmation import run_confirmation
from .test_decisions import trial
from .test_research import probe, template
from .test_research_reads import credential
from .test_strategy_versioning import grant


def test_private_governance(database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the existing formal scientific pipeline, including blind sampling, scoring and analysis.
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
    scopes = tuple(Scope)

    def enroll(human: bool) -> CommandContext:
        subject = actor(database, governance=True)
        consent = Consent(uuid4(), subject, 1, scopes, datetime.now(UTC) + timedelta(hours=1))
        claims.issue_grant(next_command(ctx, 0), consent)
        if human:
            with psycopg.connect(database) as db:
                db.execute(
                    "INSERT INTO publication_human VALUES (%s,%s,%s)",
                    (project, subject, consent.id),
                )
        return replace(ctx, actor=subject, grant=consent.id)

    reviewer, approver, service = enroll(True), enroll(True), enroll(False)
    roster = (
        credential(ctx, "author", scopes),
        credential(reviewer, "reviewer", scopes),
        credential(approver, "human", scopes),
        credential(service, "service", scopes),
    )
    host = Governance(database, project, uuid4().hex, roster)
    reads = ResearchReads(database, project, uuid4().hex, roster)
    available = OfflineLedger(tmp_path)
    arp = OfflineARP(
        database,
        Enrollment(ctx, digest("owner"), uuid4(), policy, {}, (), "s", "d", uuid4(), {}, ()),
        PreparedObjects(),
        available,
        uuid4().hex,
        frozenset(),
    )
    evidence = OfflineEvidence(database, project, uuid4().hex, roster)
    app, _ = create_offline_apps(arp, CONTRACT, ORIGIN, OBJECTS, governance=host, evidence=evidence)

    async def http(op: str, token: str, body: Fields, key: str, status: int, schema: str) -> Fields:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            response = await client.post(
                "/v1/" + op,
                json=body,
                headers={"Authorization": "Bearer " + token, "Idempotency-Key": key},
            )
            return check_arp(response, status, schema)

    def invoke(op: str, token: str, body: Fields, *, key: str = "") -> Fields:
        return host.dispatch(
            Call(op, "", key or uuid4().hex, token, "", body, {}), ledger=available
        )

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
        "PRIVATE-SYNTHETIC-TEXT",
        "shared scorer",
        "repeat with new population",
        "private study",
        1,
        "paired@1",
        2,
        (),
    )
    first = claims.append_judgment(next_command(ctx, 0), spec).judgment_ref

    def proposal(judgment: UUID) -> Fields:
        preview = invoke("previewPublication", "reviewer", dict(judgment_ref=str(judgment)))
        assert "PRIVATE-SYNTHETIC-TEXT" not in json.dumps(preview)
        return dict(
            judgment_ref=str(judgment),
            public_projection_ref=preview["public_projection_ref"],
            decision="approve",
            reason="reviewed fixed projection",
        )

    # A staff-authored formal label and unit count cannot substitute for confirmation admissions.
    declared, _ = claims.record_analysis_version(
        next_command(ctx, 0),
        snapshot_ref=snapshot,
        mode="formal",
        verdict="support",
        source_refs=(analysis,),
        summary="declared only",
        unit_ids=("claimed-unit",),
    )
    with psycopg.connect(database) as db:
        other = db.execute("SELECT id FROM claim_head WHERE id<>%s LIMIT 1", (claim,)).fetchall()[
            0
        ][0]
    unsupported = claims.append_judgment(
        next_command(ctx, 0), replace(spec, claim_ref=other, analysis_ref=declared)
    )
    with pytest.raises(Rejected, match="independence_unmet"):
        proposal(unsupported.judgment_ref)
    body = proposal(first)
    assert (
        asyncio.run(http("reviews", "author", body, uuid4().hex, 409, "Error"))["code"]
        == "INDEPENDENCE_UNMET"
    )
    assert (
        asyncio.run(http("reviews", "unknown", body, uuid4().hex, 401, "Error"))["code"]
        == "INVALID_CREDENTIAL"
    )
    rejected = asyncio.run(
        http("reviews", "reviewer", {**body, "decision": "reject"}, uuid4().hex, 201, "Review")
    )

    def publication(body: Fields, ref: str) -> Fields:
        return dict(
            judgment_ref=body["judgment_ref"],
            public_projection_ref=body["public_projection_ref"],
            independent_review_ref=ref,
            reason="human approval of exact projection",
        )

    assert (
        asyncio.run(
            http(
                "publications",
                "human",
                publication(body, rejected["review_ref"]),
                uuid4().hex,
                409,
                "Error",
            )
        )["code"]
        == "VERSION_CONFLICT"
    )
    review = asyncio.run(http("reviews", "reviewer", body, uuid4().hex, 201, "Review"))
    pub = publication(body, review["review_ref"])
    assert (
        asyncio.run(http("publications", "reviewer", pub, uuid4().hex, 409, "Error"))["code"]
        == "INDEPENDENCE_UNMET"
    )
    refusal = asyncio.run(http("publications", "service", pub, uuid4().hex, 403, "Error"))
    assert refusal["code"] == "SCOPE_DENIED"
    with psycopg.connect(database) as db:
        assert db.execute(
            """SELECT actor_id,operation,reason_code FROM governance_refusal
            WHERE correlation_id=%s""",
            (refusal["correlation_id"],),
        ).fetchone() == (service.actor, "publishReviewedJudgment", "scope_denied")
    assert (
        asyncio.run(
            http(
                "publications",
                "human",
                {**pub, "public_projection_ref": "altered"},
                uuid4().hex,
                409,
                "Error",
            )
        )["code"]
        == "VERSION_CONFLICT"
    )
    key = uuid4().hex
    release = asyncio.run(http("publications", "human", pub, key, 201, "Publication"))
    assert asyncio.run(http("publications", "human", pub, key, 201, "Publication")) == release
    # The same subject/key is reserved across staff routes, even with separate receipt keys.
    judgment_body = claims.list_judgments(ctx)[0].to_arp()["record"]
    assert (
        asyncio.run(http("judgments", "human", judgment_body, key, 409, "Error"))["code"]
        == "IDEMPOTENCY_MISMATCH"
    )
    old = release["publication_ref"]
    assert "PRIVATE-SYNTHETIC-TEXT" not in json.dumps(
        invoke("readPublication", "service", dict(publication_ref=old))
    )
    downstream = claims.record_knowledge(
        next_command(ctx, 0),
        KnowledgeSpec(claim, "derived conclusion", "unit", (first,), judgment_id=first),
    )
    second = claims.append_judgment(
        next_command(ctx, 0),
        replace(spec, base_version=1, previous_judgment_ref=first, reason="corrected scope"),
    ).judgment_ref
    second_body = proposal(second)
    second_review = invoke("recordPublicationReview", "reviewer", second_body)
    new = publication(second_body, second_review["review_ref"])
    with pytest.raises(Rejected, match="version_conflict"):
        invoke("publishReviewedJudgment", "human", new)
    with pytest.raises(Rejected, match="version_conflict"):
        invoke("correctPublication", "human", dict(**new, replaces=str(uuid4())))
    corrected = invoke("correctPublication", "human", dict(**new, replaces=old))["publication_ref"]
    with pytest.raises(Rejected, match="not_found"):
        invoke("readPublication", "service", dict(publication_ref=old))
    assert downstream.revision_ref not in {
        k.revision_ref for k in claims.query_knowledge(ctx, include_restricted=False)
    }

    def states() -> dict[str, str]:
        items = reads.query("timeline", project, "reviewer", limit=100)["items"]
        return {i["version_ref"]: i["publication_state"] for i in items}

    assert (
        states()[str(first)] == "SUPERSEDED"
        and states()[str(downstream.revision_ref)] == "needs_review"
    )
    withdraw = dict(publication_ref=corrected, reason="incomplete controls", expected_version=2)
    pending = uuid4().hex
    available.available = False
    with pytest.raises(ConnectionError, match="unavailable"):
        invoke("withdrawPublication", "human", withdraw, key=pending)
    assert states()[str(second)] == "withdrawal_pending"
    with pytest.raises(Rejected, match="not_found"):
        invoke("readPublication", "service", dict(publication_ref=corrected))
    with pytest.raises(Rejected, match="not_found"):
        claims.get_record(ctx, second, role="agent")
    assert second not in {
        j.judgment_ref for j in claims.list_judgments(ctx, include_restricted=False)
    }
    reconciler = PostgresPublications(database)
    fact = reconciler.pending_withdrawal(project, uuid5(approver.actor, pending))
    with pytest.raises(Rejected, match="deny_receipt_mismatch"):
        reconciler.confirm_withdrawal(fact, VerifiedReceipt(fact.id, "0" * 64, uuid4()))
    assert states()[str(second)] == "withdrawal_pending"
    with pytest.raises(Rejected, match="not_found"):
        claims.claim_history(ctx, claim, include_restricted=False)
    available.available = True
    result = invoke("withdrawPublication", "human", withdraw, key=pending)
    assert invoke("withdrawPublication", "human", withdraw, key=pending) == result
    assert states()[str(second)] == "WITHDRAWN"
    assert {first, second} <= {j.judgment_ref for j in claims.list_judgments(ctx)}
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM publication_confirmation").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM publication_release").fetchone() == (2,)
        assert db.execute(
            "SELECT count(*) FROM governance_refusal WHERE reason_code='scope_denied'"
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT count(*) FROM domain_event e JOIN outbox o ON o.event_id=e.id WHERE e.event_type='Publication.Withdrawn'"
        ).fetchone() == (1,)
    # A later withdrawal of a cited knowledge revision invalidates an already released judgment.
    source = claims.record_knowledge(
        next_command(ctx, 0), KnowledgeSpec(other, "calibration", "batch", (analysis,))
    )
    dependent = claims.append_judgment(
        next_command(ctx, 0),
        replace(
            spec,
            claim_ref=other,
            base_version=1,
            previous_judgment_ref=unsupported.judgment_ref,
            source_refs=(analysis, source.revision_ref),
        ),
    )
    dependent_body = proposal(dependent.judgment_ref)
    signed = invoke("recordPublicationReview", "reviewer", dependent_body)
    dependent_pub = invoke(
        "publishReviewedJudgment", "human", publication(dependent_body, signed["review_ref"])
    )
    projection_ref = dict(publication_ref=dependent_pub["publication_ref"])
    assert invoke("readPublication", "service", projection_ref)["version"] == 2
    claims.retract_knowledge(next_command(ctx, 0), source.revision_ref, "calibration withdrawn")
    with pytest.raises(Rejected, match="not_found"):
        invoke("readPublication", "service", projection_ref)
    assert states()[str(dependent.judgment_ref)] == "needs_review"
    with pytest.raises(DBAPIError, match="Refusing to remove governance history"):
        command.downgrade(Config("alembic.ini"), "m014_method_strategy")


def test_private_method_and_strategy_commands(database: str) -> None:
    case = trial(database, (1,)).research
    ctx = case.ctx
    operator = grant(database, ctx, Scope.ADMIN, Scope.POLICY)
    rtoken, htoken = uuid4().hex, uuid4().hex
    host = Governance(
        database,
        ctx.project,
        uuid4().hex,
        (credential(ctx, htoken, tuple(Scope)), credential(operator, rtoken, tuple(Scope))),
    )

    def invoke(op: str, token: str, **body: object) -> Fields:
        return host.dispatch(Call(op, "", uuid4().hex, token, "", body, {}))

    strategies = PostgresStrategies(database)
    proposer = grant(database, ctx, Scope.ADMIN)
    candidate = strategies.propose(next_command(proposer, 0), "cost-aware@1")
    strategies.evaluate(next_command(proposer, 0), candidate)
    with pytest.raises(Rejected, match="scope_denied"):
        invoke(
            "activateStrategy",
            htoken,
            strategy_ref=str(candidate),
            expected_version=0,
            reason="no human grant",
        )
    with psycopg.connect(database) as db:
        db.execute(
            "INSERT INTO publication_human VALUES (%s,%s,%s),(%s,%s,%s)",
            (ctx.project, ctx.actor, ctx.grant, ctx.project, operator.actor, operator.grant),
        )
    invoke(
        "reviewStrategy", rtoken, strategy_ref=str(candidate), assessment="pass", expected_version=0
    )
    invoke(
        "activateStrategy",
        htoken,
        strategy_ref=str(candidate),
        expected_version=0,
        reason="approved trial",
    )
    research = PostgresResearch(database)
    proposal = replace(
        probe(case), requested_tasks=(Step("gap", "unbound", "obs@1", 60, {"method_attempt": 1}),)
    )
    event = research.record_proposal(next_command(ctx, 1), case.goal.id, proposal)
    gap = research.proposal_receipt(ctx, event).steps[0][1]
    with psycopg.connect(database) as db:
        tpl, _ = template(db, ctx, case.policy, "synthetic-runtime")
        db.execute(
            """UPDATE research_template SET caps='{"method_attempt":1}' WHERE id=%s""", (tpl,)
        )
        db.execute(
            """UPDATE research_pack SET caps=caps || '{"method_attempt":1}' WHERE project_id=%s""",
            (ctx.project,),
        )
        db.execute(
            """INSERT INTO decision_template VALUES (%s,%s,false,'{}','{}',
            ARRAY['observe','isolated_validation'],true,'material@1','store@1',%s,NULL)""",
            (ctx.project, tpl, case.policy),
        )
        db.execute(
            "INSERT INTO method_lab VALUES (%s,%s,'pilot',%s,%s)",
            (ctx.project, case.goal.id, tpl, case.source),
        )
    version = uuid4()
    methods = PostgresMethods(database)
    methods.propose(next_command(ctx, 0), gap, uuid4(), version, 1, "behavior")
    invoke(
        "decideMethod",
        rtoken,
        method_ref=str(version),
        action="admit",
        expected_version=1,
        reason="isolated trial",
    )
    invoke(
        "decideMethod",
        rtoken,
        method_ref=str(version),
        action="revoke",
        expected_version=2,
        reason="stop this method",
    )
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT state FROM method_history WHERE version_id=%s ORDER BY ordinal", (version,)
        ).fetchall() == [("PROPOSED",), ("SANDBOX_READY",), ("REVOKED",)]


def test_waiting_participant_cannot_read_retracted_source(database: str) -> None:
    env = _build_env(database)
    owner = env.case.ctx
    project = owner.project
    source = env.claims.record_knowledge(
        next_command(env.staff_ctx, 0),
        KnowledgeSpec(env.lead_residual, "calibration", "private simulation", (env.case.source,)),
    )
    derived = env.claims.record_knowledge(
        next_command(env.staff_ctx, 0),
        KnowledgeSpec(
            env.lead_residual, "dependent result", "private simulation", (source.revision_ref,)
        ),
    )
    agent, grant_id = uuid4(), uuid4()
    expiry = datetime.now(UTC) + timedelta(hours=1)
    member = Enrollment(
        owner, digest("owner"), agent, env.case.policy, {}, (), "s", "d", uuid4(), {}, ()
    )
    with psycopg.connect(database) as db:
        db.execute("INSERT INTO actor VALUES (%s,%s,'agent',false,false)", (agent, uuid4()))
        db.execute(
            "INSERT INTO agent VALUES (%s,%s,'offline','1','{}','{}','offline')",
            (agent, owner.actor),
        )
        db.execute(
            """INSERT INTO arp_consent(project_id,id,owner_id,agent_id,signed,policy_id,global_generation,project_generation)
            VALUES (%s,%s,%s,%s,%s,%s,0,0)""",
            (
                project,
                grant_id,
                owner.actor,
                agent,
                Jsonb(dict(scopes=["research:read"], expires_at=expiry.isoformat())),
                env.case.policy,
            ),
        )
        token = issue_token(db, project, grant_id, "agent", expiry)
    env.claims.issue_grant(
        next_command(owner, 0),
        Consent(grant_id, agent, 1, (Scope.READ, Scope.RESEARCH_READ), expiry),
    )
    reader = ResearchReads(
        make_conninfo(database, application_name="awaiting_source"),
        project,
        uuid4().hex,
        (),
        member=member,
    )
    writer = PostgresClaims(make_conninfo(database, application_name="retract_source"))

    def visible() -> set[str]:
        return {
            row["version_ref"]
            for row in reader.query("timeline", project, token, limit=100)["items"]
        }

    impacted = {str(source.revision_ref), str(derived.revision_ref)}
    assert impacted <= visible()
    with (
        ThreadPoolExecutor(2) as workers,
        psycopg.connect(database) as lock,
        psycopg.connect(database, autocommit=True) as monitor,
    ):
        with lock.transaction():
            lock.execute("LOCK TABLE knowledge_retraction IN SHARE MODE")
            retract = workers.submit(
                writer.retract_knowledge,
                next_command(env.staff_ctx, 0),
                source.revision_ref,
                "bad calibration",
            )
            writer_pid = wait_for_block(monitor, "retract_source", lock.info.backend_pid)
            read = workers.submit(visible)
            wait_for_block(monitor, "awaiting_source", writer_pid)
        retract.result()
        assert impacted.isdisjoint(read.result())
