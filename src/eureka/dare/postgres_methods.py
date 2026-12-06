"""Private commands for the synthetic method lab. All writes share the DARE project lock."""

import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Literal
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.research import Explanation, Proposal, Step
from eureka.dare.method_store import result_digest
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_publications import require_human
from eureka.dare.postgres_research import (
    METHOD_LAB_ONLY,
    MethodBinding,
    _goal,
    _pack,
    _record,
    _sources,
)
from eureka.research_sdk.private_method import (
    CONFIGURATION_EXPECTED,
    CONFIGURATION_LAB,
    CONFIGURATION_OPERATION,
    CONFIGURATION_PROTOCOL,
    CONFIGURATION_RELEASE,
    CONFIGURATION_TASK,
    CONFIGURATION_TRIAL_COUNT,
    declaration,
    signed_plan,
)


def method_proposal(
    project: UUID, intent: UUID, proposal: UUID, claim: UUID, package: dict[str, Any]
) -> dict[str, Any]:
    """Build the 1.0 proposal from the sealed intent, before binding a method spec."""
    return dict(
        kind="method_proposal",
        project_ref=str(project),
        proposal_ref=str(proposal),
        intent_ref=str(intent),
        claim_revision_ref=f"{claim}:1",
        missing_capability=package["task_type"],
        question=package["question"],
        discriminator=package["discriminator"],
        source_refs=[s["id"] for s in package["source_versions"]],
        budget_bounds=[
            dict(unit_ref=k, maximum=n, basis_ref=str(intent))
            for k, n in sorted(package["requested_caps"].items())
        ],
        max_runtime_seconds=package["requested_seconds"],
    )


def _gap(
    db: Connection, ctx: CommandContext, intent: UUID, policy: UUID
) -> tuple[UUID, dict[str, Any], UUID]:
    goal, pkg, claimed, status = _one(
        db.execute(
            """SELECT i.goal_id,i.package,
        (SELECT l.id FROM proposed_lead l WHERE (l.project_id,l.family_ref)=(i.project_id,i.proposal_id)
         ORDER BY l.id LIMIT 1),i.status
        FROM research_intent i WHERE i.project_id=%s AND i.id=%s""",
            (ctx.project, intent),
        )
    )
    if (
        status not in ("missing_method", "missing_template")
        or not claimed
        or pkg["policy"] != str(policy)
    ):
        raise Rejected("method_gap_required")
    refs = tuple(UUID(s["id"]) for s in pkg["source_versions"])
    _sources(db, ctx, refs)
    return goal, pkg, claimed


def _lab(db: Connection, project: UUID, goal: UUID, pkg: dict[str, Any], phase: str) -> str:
    row = db.execute(
        """SELECT t.task_type, l.source_id, t.requirements, t.caps, t.max_seconds FROM method_lab l
        JOIN research_template t ON (t.project_id,t.id)=(l.project_id,l.template_id)
        JOIN decision_template d ON (d.project_id,d.template_id)=(t.project_id,t.id)
        WHERE (l.project_id,l.goal_id,l.phase)=(%s,%s,%s)
        AND t.phase=l.phase AND t.protocol=%s AND t.policy_id=%s AND t.output_schema='obs@1'
        AND d.controlled_only AND t.requirements->>'required_data_scope'='public_inputs'""",
        (project, goal, phase, pkg["protocol"], pkg["policy"]),
    ).fetchone()
    if (
        not row
        or pkg["output_schema"] != "obs@1"
        or len(pkg["source_versions"]) != 1
        or pkg["source_versions"][0]["id"] != str(row[1])
        or pkg["source_versions"][0]["visibility"] != "public"
        or (row[0] == CONFIGURATION_LAB)
        != ((pkg["protocol"], pkg["task_type"]) == (CONFIGURATION_PROTOCOL, CONFIGURATION_TASK))
        or (row[0] == CONFIGURATION_LAB and row[2].get("verification") != METHOD_LAB_ONLY)
    ):
        raise Rejected("method_lab_unavailable")
    if pkg.get("template"):
        original = _one(
            db.execute(
                """SELECT requirements,caps,max_seconds FROM research_template
            WHERE project_id=%s AND id=%s""",
                (project, pkg["template"]),
            )
        )
        if original != row[2:]:
            raise Rejected("method_template_conflict")
    return str(row[0])


def _history(
    db: Connection,
    ctx: CommandContext,
    version: UUID,
    policy: UUID,
    state: str,
    kind: str,
    record: dict[str, Any],
) -> UUID:
    event = _event(
        db,
        ctx,
        event_type=kind,
        aggregate="method",
        entity=version,
        version=ctx.expected_version + 1,
        policy=policy,
        payload=dict(state=state, record=record),
    )
    db.execute(
        "INSERT INTO method_history VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (ctx.project, version, ctx.expected_version + 1, state, ctx.actor, event, Jsonb(record)),
    )
    return event


def _compile_version(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    version: UUID,
    intent: UUID,
    spec: dict[str, Any],
    stage: str,
    snapshot: UUID | None = None,
) -> UUID:
    goal, pkg, _ = _gap(db, ctx, intent, policy)
    phase: Literal["pilot", "formal"] = "formal" if stage == "formal" else "pilot"
    if phase == "formal" and spec["outcome_rules_ref"] == CONFIGURATION_OPERATION:
        raise Rejected("method_pilot_only")
    tpl = _lab(db, ctx.project, goal, pkg, phase)
    workflow, _, pack_id, _, head = _goal(db, ctx, goal)
    if head.state != "active":
        raise Rejected("workflow_inactive")
    pack = _pack(db, ctx.project, pack_id, policy)
    refs = tuple(UUID(s["id"]) for s in pkg["source_versions"])
    parents = tuple(
        (i, s)
        for i, s in db.execute(
            """SELECT id,status FROM research_intent
        WHERE project_id=%s AND goal_id=%s AND id=ANY(%s) ORDER BY id""",
            (ctx.project, goal, [UUID(i) for i in pkg["depends_on"]]),
        )
    )
    if len(parents) != len(pkg["depends_on"]):
        raise Rejected("dependencies_pending")
    step = Step(
        "method",
        pkg["task_type"],
        pkg["output_schema"],
        pkg["requested_seconds"],
        pkg["requested_caps"],
        keep_conditions=tuple(pkg["requested_keep"]),
        independent_conditions=tuple(pkg["requested_independent"]),
        phase=phase,
        snapshot=snapshot,
    )
    proposal = Proposal(
        pkg["question"],
        refs,
        tuple(Explanation(**e) for e in pkg["explanations"]),
        pkg["discriminator"],
        (step,),
        pkg["reason"],
    )
    key = (ctx.project, version, stage, str(snapshot or ""))
    previous = db.execute(
        """SELECT intent_id FROM method_compile WHERE
        (project_id,version_id,stage,snapshot_key)=(%s,%s,%s,%s)""",
        key,
    ).fetchone()
    if previous:
        return UUID(str(previous[0]))
    event = _record(
        db,
        replace(ctx, expected_version=head.head_revision),
        goal,
        workflow,
        pack,
        proposal,
        _sources(db, ctx, refs),
        private=MethodBinding(version, spec["spec_sha256"], stage, intent, tpl, parents),
    )
    compiled, status = _one(
        db.execute(
            """SELECT i.id,i.status FROM research_intent i JOIN research_proposal p
            ON (p.project_id,p.id)=(i.project_id,i.proposal_id) WHERE i.project_id=%s AND p.decided=%s""",
            (ctx.project, event),
        )
    )
    if status not in ("compiled", "freeze_required"):
        raise Rejected("method_compile_" + status)
    db.execute("INSERT INTO method_compile VALUES (%s,%s,%s,%s,%s)", (*key, compiled))
    return UUID(str(compiled))


class PostgresMethods(PostgresAuthority):
    def history(self, ctx: CommandContext, version: UUID) -> dict[str, Any]:
        with self._authorized(ctx, Scope.POLICY) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.READ)
            number, proposal, spec, bundle = _one(
                db.execute(
                    """SELECT version,proposal,spec,bundle
                FROM method_candidate WHERE project_id=%s AND id=%s""",
                    (ctx.project, version),
                )
            )
            _sources(db, ctx, tuple(UUID(ref) for ref in proposal["source_refs"]))
            rows = db.execute(
                """SELECT ordinal,state,actor_id,event_id,record FROM method_history
                WHERE project_id=%s AND version_id=%s ORDER BY ordinal""",
                (ctx.project, version),
            )
            return dict(
                version=number,
                proposal=proposal,
                spec=spec,
                manifest=bundle["manifest"],
                **({"plan": bundle["private_plan"]} if "private_plan" in bundle else {}),
                history=[
                    dict(ordinal=n, state=s, actor=a, event=e, record=r) for n, s, a, e, r in rows
                ],
            )

    @_retry_contention
    def _write(
        self,
        ctx: CommandContext,
        scope: Scope,
        name: str,
        args: object,
        apply: Callable[[Connection, UUID], UUID],
    ) -> UUID:
        with self._authorized(ctx, scope, write_project=True) as (db, p, g):
            _authorize(db, ctx, g, Scope.READ)
            req = _request(ctx, name, args)
            if prior := _replay(db, ctx, req, g):
                return prior
            event = apply(db, p.policy_id)
            _audit(db, ctx, name, req, "private_method", event)
            _authorize(db, ctx, g, scope)
            return event

    def propose(
        self,
        ctx: CommandContext,
        intent: UUID,
        method: UUID,
        version: UUID,
        number: int,
        release: str,
    ) -> UUID:
        # Verify the installed signature outside the authoritative write transaction.
        bundle = signed_plan(release)

        def apply(db: Connection, policy: UUID) -> UUID:
            goal, pkg, claim = _gap(db, ctx, intent, policy)
            configuration_gap = (pkg["protocol"], pkg["task_type"]) == (
                CONFIGURATION_PROTOCOL,
                CONFIGURATION_TASK,
            )
            if configuration_gap != (release == CONFIGURATION_RELEASE):
                raise Rejected("method_plan_mismatch")
            _lab(db, ctx.project, goal, pkg, "pilot")
            if (
                ctx.expected_version != 0
                or type(number) is not int
                or not 1 <= number <= 2147483647
            ):
                raise Rejected("version_conflict")
            if db.execute(
                """SELECT 1 FROM method_candidate WHERE project_id=%s AND
                    (id=%s OR (method_id,version)=(%s,%s))""",
                (ctx.project, version, method, number),
            ).fetchone():
                raise Rejected("version_conflict")
            proposal = method_proposal(ctx.project, intent, version, claim, pkg)
            spec = declaration(ctx.project, version, method, pkg["protocol"], bundle)
            if not all(
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", ref)
                for ref in (pkg["task_type"], pkg["protocol"], *pkg["requested_caps"])
            ):
                raise Rejected("invalid_method_reference")
            if (
                pkg["requested_caps"].get("method_attempt", 0) < 1
                or not proposal["discriminator"].strip()
            ):
                raise Rejected("unbounded_method")
            db.execute(
                "INSERT INTO method_candidate VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    version,
                    method,
                    number,
                    intent,
                    ctx.actor,
                    policy,
                    Jsonb(proposal),
                    Jsonb(spec),
                    Jsonb(bundle),
                ),
            )
            return _history(db, ctx, version, policy, "PROPOSED", "Method.Proposed", proposal)

        return self._write(
            ctx, Scope.ADMIN, "propose_method", [intent, method, version, number, release], apply
        )

    def decide(
        self,
        ctx: CommandContext,
        version: UUID,
        action: Literal["admit", "pilot", "formal", "revoke", "reject"],
        reason: str,
    ) -> UUID:
        def apply(db: Connection, policy: UUID) -> UUID:
            intent, spec, author, current, ordinal, reviewer_team, author_team = _one(
                db.execute(
                    """SELECT c.intent_id,c.spec,c.author,
                h.state,h.ordinal,a.team_id,b.team_id FROM method_candidate c JOIN method_history h
                ON (h.project_id,h.version_id)=(c.project_id,c.id)
                JOIN actor a ON a.id=%s AND a.kind='governance' JOIN actor b ON b.id=c.author
                WHERE c.project_id=%s AND c.id=%s AND (c.policy_id=%s OR %s='revoke')
                ORDER BY h.ordinal DESC LIMIT 1""",
                    (ctx.actor, ctx.project, version, policy, action),
                )
            )
            if (
                not isinstance(reason, str)
                or not 0 < len(reason.strip()) <= 4096
                or ordinal != ctx.expected_version
            ):
                raise Rejected("version_conflict")
            if spec["outcome_rules_ref"] == CONFIGURATION_OPERATION:
                require_human(db, ctx)
            if action != "revoke" and (ctx.actor == author or reviewer_team == author_team):
                raise Rejected("independent_method_review")
            states = {
                "admit": ("PROPOSED", "SANDBOX_READY"),
                "pilot": ("TESTED", "PILOT_APPROVED"),
                "formal": ("PILOT_APPROVED", "FORMAL_APPROVED"),
            }
            if action in ("revoke", "reject"):
                if current in ("REJECTED", "REVOKED") or (
                    action == "reject" and current not in ("PROPOSED", "SANDBOX_READY", "TESTED")
                ):
                    raise Rejected("invalid_method_transition")
                target = "REVOKED" if action == "revoke" else "REJECTED"
            elif action in states and current == states[action][0]:
                target = states[action][1]
            else:
                raise Rejected("invalid_method_transition")
            if (
                action == "formal"
                and db.execute(
                    """SELECT 1 FROM method_history h JOIN actor a ON a.id=h.actor_id
                WHERE h.project_id=%s AND h.version_id=%s AND h.state IN ('TESTED','PILOT_APPROVED') AND a.team_id=%s""",
                    (ctx.project, version, reviewer_team),
                ).fetchone()
            ):
                raise Rejected("independent_method_review")
            record: dict[str, Any] = dict(reason=reason)
            if action in ("pilot", "formal", "revoke"):
                record.update(
                    kind="activation",
                    project_ref=str(ctx.project),
                    subject_kind="method",
                    subject_version_ref=str(version),
                    protocol_ref=spec["protocol_ref"],
                    stage="revoked" if action == "revoke" else action,
                    approval_ref=str(ctx.command_id),
                    policy_ref=str(policy),
                )
            kind = {"admit": "Method.TrialAdmitted", "reject": "Method.ValidationRecorded"}.get(
                action, "Method.ActivationChanged"
            )
            event = _history(db, ctx, version, policy, target, kind, record)
            if action in ("admit", "pilot", "formal"):
                _compile_version(
                    db,
                    replace(ctx, causation_id=event),
                    policy,
                    version,
                    intent,
                    spec,
                    "trial" if action == "admit" else action,
                )
            return event

        return self._write(ctx, Scope.POLICY, "decide_method", [version, action, reason], apply)

    def compile_frozen(self, ctx: CommandContext, version: UUID, snapshot: UUID) -> UUID:
        def apply(db: Connection, policy: UUID) -> UUID:
            intent, spec, ordinal, state = _one(
                db.execute(
                    """SELECT c.intent_id,c.spec,h.ordinal,h.state
                FROM method_candidate c JOIN method_history h ON (h.project_id,h.version_id)=(c.project_id,c.id)
                WHERE c.project_id=%s AND c.id=%s AND c.policy_id=%s ORDER BY h.ordinal DESC LIMIT 1""",
                    (ctx.project, version, policy),
                )
            )
            if state != "FORMAL_APPROVED" or ordinal != ctx.expected_version:
                raise Rejected("method_not_active")
            if not db.execute(
                """SELECT 1 FROM method_compile m JOIN frozen_snapshot s
                    ON (s.project_id,s.basis_id)=(m.project_id,m.intent_id) JOIN confirmation_batch b
                    ON (b.project_id,b.snapshot_id)=(s.project_id,s.id)
                    JOIN method_candidate c ON (c.project_id,c.id)=(m.project_id,m.version_id)
                    WHERE m.project_id=%s AND m.version_id=%s AND m.stage='formal' AND s.id=%s
                    AND s.archive->'research_method'=c.bundle
                    AND s.archive->>'research_project'=m.project_id::text
                    AND s.archive->'plan'->>'analysis_code_ref'=c.spec->>'primitive_plan_ref'""",
                (ctx.project, version, snapshot),
            ).fetchone():
                raise Rejected("freeze_required")
            compiled = _compile_version(db, ctx, policy, version, intent, spec, "formal", snapshot)
            event, status = _one(
                db.execute(
                    """SELECT p.decided,i.status FROM research_intent i JOIN research_proposal p
                ON (p.project_id,p.id)=(i.project_id,i.proposal_id) WHERE i.project_id=%s AND i.id=%s""",
                    (ctx.project, compiled),
                )
            )
            if status != "compiled":
                raise Rejected("freeze_required")
            return UUID(str(event))

        return self._write(ctx, Scope.ADMIN, "compile_frozen_method", [version, snapshot], apply)

    def record_trial(self, ctx: CommandContext, version: UUID, run: UUID) -> UUID:
        def apply(db: Connection, policy: UUID) -> UUID:
            row = db.execute(
                """SELECT c.spec, h.ordinal, rr.output, a.sha256, a.id,
                ARRAY(SELECT bl.event_id FROM budget_ledger bl JOIN budget_account b
                  ON (b.project_id,b.id)=(bl.project_id,bl.account_id)
                  WHERE bl.project_id=c.project_id AND bl.run_id=r.id AND b.unit_ref='method_attempt' AND bl.kind='settle'
                  AND bl.amount>0 ORDER BY bl.account_id),v.passed
                FROM method_candidate c JOIN method_compile m ON (m.project_id,m.version_id)=(c.project_id,c.id) AND m.stage='trial'
                JOIN decision_task d ON (d.project_id,d.intent_id)=(m.project_id,m.intent_id)
                JOIN run r ON (r.project_id,r.task_id)=(d.project_id,d.task_id)
                JOIN task_validation v ON (v.project_id,v.task_id,v.run_id)=(r.project_id,r.task_id,r.id)
                JOIN method_invocation inv ON (inv.project_id,inv.run_id,inv.version_id)=(c.project_id,r.id,c.id)
                JOIN method_result rr ON (rr.project_id,rr.run_id)=(inv.project_id,inv.run_id)
                JOIN artifact_version a ON (a.project_id,a.producer_run)=(r.project_id,r.id)
                JOIN LATERAL (SELECT state,ordinal FROM method_history WHERE project_id=c.project_id AND version_id=c.id
                    ORDER BY ordinal DESC LIMIT 1) h ON h.state='SANDBOX_READY'
                JOIN actor reviewer ON reviewer.id=%s AND reviewer.kind='governance'
                JOIN actor author ON author.id=c.author AND author.team_id<>reviewer.team_id
                JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                JOIN actor executor ON executor.id=l.actor_id AND executor.team_id<>reviewer.team_id
                WHERE c.project_id=%s AND c.id=%s AND c.policy_id=%s AND r.id=%s""",
                (ctx.actor, ctx.project, version, policy, run),
            ).fetchall()
            if len(row) != 1 or row[0][1] != ctx.expected_version or not row[0][5]:
                raise Rejected("method_trial_evidence_required")
            spec, _, out, sha, artifact, entries, validated = row[0]
            configuration = spec["outcome_rules_ref"] == CONFIGURATION_OPERATION
            if configuration:
                require_human(db, ctx)
            checks_pass = (
                out.get("checks") == CONFIGURATION_EXPECTED
                and out.get("count") == CONFIGURATION_TRIAL_COUNT
                if configuration
                else out.get("positive") == 1 and out.get("negative") == -1
            )
            passed = validated and checks_pass and sha == result_digest(out)
            record = dict(
                kind="method_validation",
                project_ref=str(ctx.project),
                method_version_ref=str(version),
                run_refs=[str(run)],
                positive_fixture_ref=(
                    "configuration-identity.positive@1" if configuration else "binary.0-1@1"
                ),
                negative_fixture_ref=(
                    "configuration-identity.negative-unknown@1" if configuration else "binary.1-0@1"
                ),
                security_test_ref="signed-evp-bounded@1",
                resource_report_ref=str(run),
                reviewer_ref=str(ctx.actor),
                outcome="pass" if passed else "fail",
                reason=(
                    "Independent configuration identity fixture comparison"
                    if configuration
                    else "Independent signed pair fixture comparison"
                ),
            )
            event = _history(
                db,
                ctx,
                version,
                policy,
                "TESTED" if passed else "REJECTED",
                "Method.TrialCompleted" if passed else "Method.ValidationRecorded",
                record,
            )
            return event

        return self._write(ctx, Scope.POLICY, "record_method_trial", [version, run], apply)
