"""Private staff entrance. Only the two approved ARP operations can be mounted on HTTP."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Literal, cast
from uuid import UUID, uuid4, uuid5

from psycopg import Connection

from eureka.arp_evidence import OfflineEvidence
from eureka.dare.application import DenyLedger
from eureka.dare.arp import Call
from eureka.dare.arp_access import Fields, digest, identifier
from eureka.dare.domain.authority import DenyFact, Rejected, Scope
from eureka.dare.postgres import _clock, _global, _project, _retry_contention
from eureka.dare.postgres_methods import PostgresMethods
from eureka.dare.postgres_publications import PostgresPublications, require_human
from eureka.dare.postgres_strategies import PostgresStrategies

GOVERNANCE_OPERATIONS = {"recordPublicationReview", "publishReviewedJudgment"}
_SCOPES = {
    "readPublication": Scope.RESEARCH_READ,
    "previewPublication": Scope.PUBLICATION_REVIEW,
    "recordPublicationReview": Scope.PUBLICATION_REVIEW,
    "publishReviewedJudgment": Scope.PUBLICATION_APPROVE,
    "correctPublication": Scope.PUBLICATION_APPROVE,
    "withdrawPublication": Scope.PUBLICATION_APPROVE,
    "decideMethod": Scope.POLICY,
    "reviewStrategy": Scope.ADMIN,
    "activateStrategy": Scope.POLICY,
}


class _Bound:
    def __init__(self, db: Connection) -> None:
        self.db = db

    @contextmanager
    def _transaction(self, project: UUID, actor: UUID | None) -> Iterator[Connection]:
        self.db.execute("SELECT set_config('eureka.actor_id',%s,true)", (str(actor or ""),))
        yield self.db


class _Publications(_Bound, PostgresPublications):
    pass


class _Methods(_Bound, PostgresMethods):
    pass


class _Strategies(_Bound, PostgresStrategies):
    pass


class Governance(OfflineEvidence):
    def dispatch(self, call: Call, *, ledger: DenyLedger | None = None) -> Fields:
        if call.op not in _SCOPES:
            raise Rejected("not_found")
        try:
            result = self._execute(call)
        except Rejected as exc:
            # Failed business transaction has rolled back. Record only the stable reason and
            # server-bound principal, never the bearer or possibly restricted request text.
            cred = self._staff.get(digest(call.bearer))
            if cred:
                with self._transaction(self.project, cred.ctx.actor) as db:
                    db.execute(
                        """INSERT INTO governance_refusal(project_id,actor_id,grant_id,command_id,
                         operation,reason_code,correlation_id) SELECT project_id,actor_id,id,%s,%s,%s,%s
                         FROM grant_record WHERE project_id=%s AND actor_id=%s AND id=%s""",
                        (
                            uuid5(cred.ctx.actor, call.key),
                            call.op,
                            str(exc),
                            uuid4(),
                            self.project,
                            cred.ctx.actor,
                            cred.ctx.grant,
                        ),
                    )
            raise
        if isinstance(result, DenyFact):
            if ledger is None:
                raise Rejected("unavailable")
            event = PostgresPublications(self._db).confirm_withdrawal(
                result, ledger.append_and_verify(result)
            )
            return dict(event_ref=str(event))
        return result

    @_retry_contention
    def _execute(self, call: Call) -> Fields | DenyFact:
        # Reject unknown/agent credentials before acquiring the project write gate.
        if digest(call.bearer) not in self._staff:
            raise Rejected("invalid_credential")
        with self._transaction(self.project, None) as db:
            _global(db)
            _project(db, self.project, exclusive=True)
            _, ctx, scopes, expires, _ = self._authenticate(db, call)
            ctx = replace(ctx, command_id=uuid5(ctx.actor, call.key))
            if _SCOPES[call.op] not in scopes:
                raise Rejected("scope_denied")
            if not call.key and call.op not in ("previewPublication", "readPublication"):
                raise Rejected("bad_request")
            body = call.body
            commands = _Publications(db)
            result: Fields | DenyFact
            if call.op == "readPublication":
                result = commands.released_projection(ctx, identifier(body["publication_ref"]))
            elif call.op == "previewPublication":
                result = commands.preview(ctx, identifier(body["judgment_ref"]))
            elif call.op == "recordPublicationReview":
                result = commands.record_review(
                    ctx,
                    identifier(body["judgment_ref"]),
                    body["public_projection_ref"],
                    body["decision"],
                    body["reason"],
                )
            elif call.op in ("publishReviewedJudgment", "correctPublication"):
                old = identifier(body["replaces"]) if call.op == "correctPublication" else None
                result = commands.publish(
                    ctx,
                    identifier(body["judgment_ref"]),
                    identifier(body["independent_review_ref"]),
                    body["public_projection_ref"],
                    body["reason"],
                    replaces=old,
                )
            else:
                require_human(db, ctx)
                ctx = replace(ctx, expected_version=body["expected_version"])
                if call.op == "withdrawPublication":
                    result = commands.begin_withdrawal(
                        ctx, identifier(body["publication_ref"]), body["reason"]
                    )
                elif call.op == "decideMethod":
                    action = body["action"]
                    if action not in ("admit", "pilot", "formal", "revoke", "reject"):
                        raise Rejected("bad_request")
                    event = _Methods(db).decide(
                        ctx,
                        identifier(body["method_ref"]),
                        cast(Literal["admit", "pilot", "formal", "revoke", "reject"], action),
                        body["reason"],
                    )
                    result = dict(event_ref=str(event))
                elif call.op == "reviewStrategy":
                    review = _Strategies(db).review(
                        ctx, identifier(body["strategy_ref"]), body["assessment"]
                    )
                    result = dict(review_ref=str(review))
                else:
                    event = _Strategies(db).activate(
                        ctx, identifier(body["strategy_ref"]), body["reason"]
                    )
                    result = dict(event_ref=str(event))
            if expires <= _clock(db):
                raise Rejected("revoked")
            return result
