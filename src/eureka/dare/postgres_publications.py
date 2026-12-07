"""Private DARE governance over immutable judgments and independently confirmed samples."""

from typing import cast
from uuid import UUID, uuid5

from psycopg import Connection

from eureka.dare.application import DenyLedger
from eureka.dare.arp_access import Fields
from eureka.dare.domain.authority import (
    CommandContext,
    Denial,
    DenyFact,
    Rejected,
    Scope,
    VerifiedReceipt,
)
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _clock,
    _digest,
    _event,
    _global,
    _one,
    _project,
    _replay,
    _request,
    _retry_contention,
)


def _reason(reason: str) -> None:
    if not isinstance(reason, str) or not 0 < len(reason.strip()) <= 4096:
        raise Rejected("schema_invalid")


def require_human(db: Connection, ctx: CommandContext) -> UUID:
    row = db.execute(
        """SELECT a.team_id FROM publication_human h JOIN actor a ON a.id=h.actor_id
        WHERE h.project_id=%s AND h.grant_id=%s AND h.actor_id=%s AND a.kind='governance'""",
        (ctx.project, ctx.grant, ctx.actor),
    ).fetchone()
    if row is None:
        raise Rejected("scope_denied")
    return cast(UUID, row[0])


def _evidence(db: Connection, project: UUID, judgment: UUID, *, current: bool = True) -> Fields:
    row = db.execute(
        """SELECT j.version,j.assessment,j.independent_units,e.sha256,
          a.sha256,f.digest,j.analysis_ref,j.analysis_mode,a.metadata->>'mode',
          (SELECT count(*) FROM confirmed_unit u WHERE (u.project_id,u.analysis_id)=(j.project_id,j.analysis_ref)),
          h.latest_judgment_id
        FROM evidence_judgment j JOIN entity_version e ON (e.project_id,e.id)=(j.project_id,j.id)
        JOIN entity_version a ON (a.project_id,a.id)=(j.project_id,j.analysis_ref)
        JOIN frozen_snapshot f ON (f.project_id,f.id)=(j.project_id,j.snapshot_ref)
        JOIN claim_head h ON (h.project_id,h.id)=(j.project_id,j.claim_id)
        WHERE j.project_id=%s AND j.id=%s AND e.visibility<>'hidden' AND a.visibility<>'hidden'
          AND NOT EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(j.project_id,j.id))
          AND NOT EXISTS (SELECT FROM confirmation_withdrawal w WHERE
              (w.project_id,w.protocol_id)=(f.project_id,f.protocol_id))""",
        (project, judgment),
    ).fetchone()
    if row is None:
        raise Rejected("not_found")
    (
        version,
        assessment,
        units,
        evidence_hash,
        analysis_hash,
        snapshot_hash,
        _,
        mode,
        origin,
        confirmed,
        latest,
    ) = row
    if current and latest != judgment:
        raise Rejected("version_conflict")
    if origin != "formal" or mode != "preregistered" or not 0 < units == confirmed:
        raise Rejected("independence_unmet")
    # Closed projection: no source text, private references or unreviewed arbitrary payload.
    return dict(
        judgment_ref=str(judgment),
        version=version,
        assessment=assessment,
        independent_units=units,
        evidence_sha256=evidence_hash,
        analysis_sha256=analysis_hash,
        snapshot_sha256=snapshot_hash,
    )


def _independent(db: Connection, project: UUID, judgment: UUID, team: UUID) -> None:
    conflict = db.execute(
        """WITH RECURSIVE sources(id) AS (
      SELECT %(judgment)s::uuid UNION
      SELECT pe.to_version_id FROM sources s JOIN provenance_edge pe ON pe.from_version_id=s.id
        WHERE pe.project_id=%(project)s
    ), research_versions(id) AS (
      SELECT r.manifest_ref FROM sources s JOIN research_support r ON (r.project_id,r.judgment_ref)=(%(project)s,s.id)
      UNION SELECT (l->>'version_ref')::uuid FROM research_versions s JOIN research_version v
        ON (v.project_id,v.version_ref)=(%(project)s,s.id) CROSS JOIN LATERAL jsonb_array_elements(v.links) l
    ), contributors(actor_id) AS (
      SELECT v.actor_ref FROM research_versions r JOIN research_version v ON (v.project_id,v.version_ref)=(%(project)s,r.id)
      UNION SELECT e.owner_actor_id FROM sources s JOIN entity_version e ON e.id=s.id AND e.project_id=%(project)s
      UNION SELECT c.recorded_by FROM claim_revision c JOIN evidence_judgment j
        ON (c.project_id,c.lead_id)=(j.project_id,j.claim_id) AND c.rev<=j.claim_rev
        WHERE j.id=%(judgment)s AND j.project_id=%(project)s
      UNION SELECT x.actor_id FROM evidence_judgment j JOIN confirmed_unit u
        ON (u.project_id,u.analysis_id)=(j.project_id,j.analysis_ref) JOIN sample_exposure x
        ON x.project_id=u.project_id AND (x.source_id=u.source_id OR x.unit_id=u.unit_id)
        WHERE j.id=%(judgment)s AND j.project_id=%(project)s
    ) SELECT 1 FROM contributors c JOIN actor a ON a.id=c.actor_id WHERE a.team_id=%(team)s""",
        dict(judgment=judgment, project=project, team=team),
    ).fetchone()
    if conflict:
        raise Rejected("independence_unmet")


def _review(db: Connection, project: UUID, review: UUID) -> Fields:
    row = db.execute(
        """SELECT judgment_id,projection,approved,reason,at,reviewer
        FROM publication_review WHERE project_id=%s AND id=%s""",
        (project, review),
    ).fetchone()
    if row is None:
        raise Rejected("not_found")
    judgment, projection, approved, reason, at, reviewer = row
    return dict(
        review_ref=str(review),
        reviewer_ref=str(reviewer),
        recorded_at=at.isoformat(),
        record=dict(
            judgment_ref=str(judgment),
            public_projection_ref=projection,
            decision="approve" if approved else "reject",
            reason=reason,
        ),
    )


class PostgresPublications(PostgresAuthority):
    def released_projection(self, ctx: CommandContext, publication: UUID) -> Fields:
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _grant):
            row = db.execute(
                """SELECT p.judgment_id,r.projection FROM publication_release p
                JOIN publication_review r ON (r.project_id,r.id)=(p.project_id,p.review_id)
                WHERE p.project_id=%s AND p.id=%s""",
                (ctx.project, publication),
            ).fetchone()
            if row is None:
                raise Rejected("not_found")
            content = _evidence(db, ctx.project, row[0], current=False)
            if _digest(content) != row[1]:
                raise Rejected("not_found")
            return content

    def preview(self, ctx: CommandContext, judgment: UUID) -> Fields:
        with self._authorized(ctx, Scope.PUBLICATION_REVIEW) as (db, _, _grant):
            content = _evidence(db, ctx.project, judgment)
            return dict(public_projection_ref=_digest(content), content=content)

    @_retry_contention
    def record_review(
        self, ctx: CommandContext, judgment: UUID, projection: str, decision: str, reason: str
    ) -> Fields:
        _reason(reason)
        if decision not in ("approve", "reject"):
            raise Rejected("schema_invalid")
        review_id = uuid5(ctx.actor, ctx.command_id.hex)
        req = _request(ctx, "publication_review", [judgment, projection, decision, reason])
        with self._authorized(ctx, Scope.PUBLICATION_REVIEW, write_project=True) as (db, p, g):
            if _replay(db, ctx, req, g):
                return _review(db, ctx.project, review_id)
            team = _one(
                db.execute(
                    "SELECT team_id FROM actor WHERE id=%s AND kind='governance'", (ctx.actor,)
                )
            )[0]
            _independent(db, ctx.project, judgment, team)
            if db.execute(
                "SELECT 1 FROM publication_release WHERE project_id=%s AND judgment_id=%s",
                (ctx.project, judgment),
            ).fetchone():
                raise Rejected("version_conflict")
            if decision == "approve":
                if _digest(_evidence(db, ctx.project, judgment)) != projection:
                    raise Rejected("version_conflict")
            elif not db.execute(
                "SELECT 1 FROM evidence_judgment WHERE project_id=%s AND id=%s AND visibility<>'hidden'",
                (ctx.project, judgment),
            ).fetchone():
                raise Rejected("not_found")
            db.execute(
                """INSERT INTO publication_review(project_id,id,judgment_id,projection,policy_id,reviewer,review_grant,consent_version,approved,reason)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    review_id,
                    judgment,
                    projection,
                    p.policy_id,
                    ctx.actor,
                    ctx.grant,
                    ctx.consent_version,
                    decision == "approve",
                    reason,
                ),
            )
            event = _event(
                db,
                ctx,
                event_type="Publication.Reviewed",
                aggregate="publication",
                entity=review_id,
                version=1,
                policy=p.policy_id,
                payload=dict(judgment=judgment, projection=projection, decision=decision),
            )
            _audit(db, ctx, "publication_review", req, decision, event)
            _authorize(db, ctx, g, Scope.PUBLICATION_REVIEW)
            return _review(db, ctx.project, review_id)

    @_retry_contention
    def publish(
        self,
        ctx: CommandContext,
        judgment: UUID,
        review: UUID,
        projection: str,
        reason: str,
        *,
        replaces: UUID | None = None,
    ) -> Fields:
        _reason(reason)
        req = _request(ctx, "publish", [judgment, review, projection, reason, replaces])
        with self._authorized(ctx, Scope.PUBLICATION_APPROVE, write_project=True) as (db, p, g):
            team = require_human(db, ctx)
            replay = _replay(db, ctx, req, g)
            if not replay:
                current = db.execute(
                    """SELECT r.id,r.approved,r.projection,r.policy_id,a.team_id,
                    NOT g.pending AND g.revoked_at IS NULL AND g.expires_at>clock_timestamp()
                      AND g.consent_version=r.consent_version AND 'publication:review'=ANY(g.scopes)
                    FROM publication_review r JOIN actor a ON a.id=r.reviewer JOIN grant_record g
                    ON (g.project_id,g.id)=(r.project_id,r.review_grant)
                    WHERE r.project_id=%s AND r.judgment_id=%s ORDER BY r.seq DESC LIMIT 1""",
                    (ctx.project, judgment),
                ).fetchone()
                if current is None or current[:4] != (review, True, projection, p.policy_id):
                    raise Rejected("version_conflict")
                if not current[5]:
                    raise Rejected("revoked")
                if current[4] == team:
                    raise Rejected("independence_unmet")
                _independent(db, ctx.project, judgment, team)
                if _digest(_evidence(db, ctx.project, judgment)) != projection:
                    raise Rejected("version_conflict")
                prior = db.execute(
                    """SELECT p.id,j.version FROM publication_release p JOIN evidence_judgment j
                    ON (j.project_id,j.id)=(p.project_id,p.judgment_id) JOIN evidence_judgment target
                    ON (target.project_id,target.claim_id)=(j.project_id,j.claim_id)
                    WHERE target.project_id=%s AND target.id=%s AND NOT EXISTS
                      (SELECT FROM publication_release n WHERE (n.project_id,n.replaces)=(p.project_id,p.id))
                    AND NOT EXISTS (SELECT FROM publication_withdrawal w WHERE (w.project_id,w.review_id)=(p.project_id,p.review_id))""",
                    (ctx.project, judgment),
                ).fetchone()
                if (prior[0] if prior else None) != replaces or (prior and prior[0] == review):
                    raise Rejected("version_conflict")
                db.execute(
                    """INSERT INTO publication_release(project_id,id,review_id,judgment_id,replaces,approver,reason)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (ctx.project, review, review, judgment, replaces, ctx.actor, reason),
                )
                if replaces:
                    if db.execute(
                        "SELECT 1 FROM publication_blocked WHERE project_id=%s AND id=%s",
                        (ctx.project, judgment),
                    ).fetchone():
                        raise Rejected("version_conflict")
                    _event(
                        db,
                        ctx,
                        event_type="Evidence.Published",
                        aggregate="publication",
                        entity=replaces,
                        version=3,
                        policy=p.policy_id,
                        payload=dict(replaced_by=review),
                    )
                event = _event(
                    db,
                    ctx,
                    event_type="Evidence.Published",
                    aggregate="publication",
                    entity=review,
                    version=2,
                    policy=p.policy_id,
                    payload=dict(
                        judgment=judgment, review=review, projection=projection, replaces=replaces
                    ),
                )
                _audit(db, ctx, "publish", req, "human_approved", event)
            at = _one(
                db.execute(
                    """SELECT at FROM publication_release p WHERE project_id=%s AND id=%s
                AND NOT EXISTS (SELECT FROM publication_blocked b WHERE (b.project_id,b.id)=(p.project_id,p.judgment_id))""",
                    (ctx.project, review),
                )
            )[0]
            _authorize(db, ctx, g, Scope.PUBLICATION_APPROVE)
            return dict(
                publication_ref=str(review),
                judgment_ref=str(judgment),
                review_ref=str(review),
                published_at=at.isoformat(),
            )

    @_retry_contention
    def begin_withdrawal(self, ctx: CommandContext, publication: UUID, reason: str) -> DenyFact:
        _reason(reason)
        req = _request(ctx, "withdraw_publication", [publication, reason])
        with self._authorized(ctx, Scope.PUBLICATION_APPROVE, write_project=True) as (db, _, g):
            require_human(db, ctx)
            row = db.execute(
                """SELECT request,review_id,version,at,sha256 FROM publication_withdrawal
                WHERE project_id=%s AND id=%s""",
                (ctx.project, ctx.command_id),
            ).fetchone()
            if row:
                if row[0] != req or Scope.READ not in g.scopes:
                    raise Rejected("command_conflict")
                return DenyFact(
                    ctx.command_id,
                    ctx.project,
                    Denial.WITHDRAW_PUBLICATION,
                    row[1],
                    row[2],
                    row[3],
                    req,
                    row[4],
                )
            _replay(db, ctx, req, g)
            state = db.execute(
                """SELECT CASE WHEN p.id IS NULL THEN 1 ELSE 2 END
              FROM publication_review r LEFT JOIN publication_release p ON (p.project_id,p.id)=(r.project_id,r.id)
              WHERE r.project_id=%s AND r.id=%s AND r.approved
              AND NOT EXISTS (SELECT FROM publication_review newer WHERE newer.project_id=r.project_id
                AND newer.judgment_id=r.judgment_id AND newer.seq>r.seq)
              AND NOT EXISTS (SELECT FROM publication_withdrawal w WHERE (w.project_id,w.review_id)=(r.project_id,r.id))
              AND NOT EXISTS (SELECT FROM publication_release n WHERE (n.project_id,n.replaces)=(r.project_id,r.id))""",
                (ctx.project, publication),
            ).fetchone()
            if not state or state[0] != ctx.expected_version:
                raise Rejected("version_conflict")
            at = _clock(db)
            version = state[0] + 1
            sha = _digest(
                [
                    ctx.command_id,
                    ctx.project,
                    Denial.WITHDRAW_PUBLICATION,
                    publication,
                    version,
                    at,
                    req,
                ]
            )
            db.execute(
                """INSERT INTO publication_withdrawal VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    ctx.command_id,
                    publication,
                    ctx.actor,
                    ctx.grant,
                    ctx.consent_version,
                    ctx.correlation_id,
                    ctx.causation_id,
                    version,
                    reason,
                    req,
                    sha,
                    at,
                ),
            )
            _audit(db, ctx, "deny_pending", req, "withdraw_publication", None)
            return DenyFact(
                ctx.command_id,
                ctx.project,
                Denial.WITHDRAW_PUBLICATION,
                publication,
                version,
                at,
                req,
                sha,
            )

    def pending_withdrawal(self, project: UUID, denial_id: UUID) -> DenyFact:
        """Trusted reconciler lookup after loss of the originating staff session."""
        with self._transaction(project, None) as db:
            target, version, at, request, sha = _one(
                db.execute(
                    """SELECT review_id,version,at,request,sha256
                FROM publication_withdrawal WHERE project_id=%s AND id=%s""",
                    (project, denial_id),
                )
            )
            return DenyFact(
                denial_id, project, Denial.WITHDRAW_PUBLICATION, target, version, at, request, sha
            )

    @_retry_contention
    def confirm_withdrawal(self, fact: DenyFact, receipt: VerifiedReceipt) -> UUID:
        with self._transaction(fact.project, None) as db:
            gate = _global(db)
            project = _project(db, fact.project, exclusive=True)
            row = _one(
                db.execute(
                    """SELECT review_id,actor_id,grant_id,consent_version,correlation_id,causation_id,version,request,sha256,at
                FROM publication_withdrawal WHERE project_id=%s AND id=%s""",
                    (fact.project, fact.id),
                )
            )
            target, actor, grant, consent, correlation, cause, version, req, sha, at = row
            if fact != DenyFact(
                fact.id, fact.project, Denial.WITHDRAW_PUBLICATION, target, version, at, req, sha
            ) or (receipt.fact_id, receipt.fact_sha256) != (fact.id, sha):
                raise Rejected("deny_receipt_mismatch")
            prior = db.execute(
                "SELECT receipt,event_id FROM publication_confirmation WHERE project_id=%s AND id=%s",
                (fact.project, fact.id),
            ).fetchone()
            if prior:
                if prior[0] != receipt.receipt_ref:
                    raise Rejected("deny_receipt_mismatch")
                return cast(UUID, prior[1])
            ctx = CommandContext(
                fact.project,
                actor,
                grant,
                consent,
                gate.generation,
                project.generation,
                version - 1,
                fact.id,
                correlation,
                cause,
            )
            event = _event(
                db,
                ctx,
                event_type="Publication.Withdrawn",
                aggregate="publication",
                entity=target,
                version=version,
                policy=project.policy_id,
                payload=dict(deny_id=fact.id, target=target),
            )
            db.execute(
                "INSERT INTO publication_confirmation VALUES (%s,%s,%s,%s)",
                (fact.project, fact.id, receipt.receipt_ref, event),
            )
            _audit(db, ctx, "deny_confirmed", req, "withdraw_publication", event)
            return event

    def withdraw(
        self, ctx: CommandContext, publication: UUID, reason: str, ledger: DenyLedger
    ) -> UUID:
        fact = self.begin_withdrawal(ctx, publication, reason)
        return self.confirm_withdrawal(fact, ledger.append_and_verify(fact))
