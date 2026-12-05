"""Private project commands for a pre-registered comparison and governance activation."""

from typing import Any, Literal
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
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
from eureka.dare.postgres_decisions import _close_permit
from eureka.research_sdk.analyzer_v1 import digest
from eureka.strategy_trial import PROTOCOL, compare, freeze_plan


def _recorded(db: Connection, ctx: CommandContext, request: str) -> bool:
    # Trial records have no business event. Their stable receipt is the command ID.
    row = db.execute(
        """SELECT request_sha256 FROM audit
        WHERE project_id=%s AND actor_id=%s AND command_id=%s""",
        (ctx.project, ctx.actor, ctx.command_id),
    ).fetchone()
    if row and row[0] != request:
        raise Rejected("command_conflict")
    return row is not None


class PostgresStrategies(PostgresAuthority):
    @_retry_contention
    def propose(self, ctx: CommandContext, ranker: str) -> UUID:
        request = _request(ctx, "strategy_plan", ranker)
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if _recorded(db, ctx, request):
                return ctx.command_id
            active, algorithm, rotation, low, middle = _one(
                db.execute(
                    """SELECT id,ranker,rotation,low_max,middle_max FROM active_decision_policy
                WHERE project_id=%s AND policy_id=%s""",
                    (ctx.project, project.policy_id),
                )
            )
            plan = freeze_plan(algorithm, ranker, rotation, low, middle)
            db.execute(
                """INSERT INTO strategy_plan(project_id,candidate_id,baseline_id,author,plan)
                VALUES (%s,%s,%s,%s,%s)""",
                (ctx.project, ctx.command_id, active, ctx.actor, Jsonb(plan)),
            )
            _authorize(db, ctx, grant, Scope.ADMIN)
            _audit(db, ctx, "strategy_plan", request, "plan_frozen", None)
            return ctx.command_id

    @_retry_contention
    def evaluate(self, ctx: CommandContext, candidate: UUID) -> UUID:
        request = _request(ctx, "evaluate_strategy", candidate)
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if _recorded(db, ctx, request):
                return ctx.command_id
            plan, existing = _one(
                db.execute(
                    """SELECT s.plan,e.id FROM strategy_plan s
                JOIN decision_policy b ON (b.project_id,b.id)=(s.project_id,s.baseline_id)
                LEFT JOIN strategy_evaluation e ON (e.project_id,e.candidate_id)=(s.project_id,s.candidate_id)
                WHERE s.project_id=%s AND s.candidate_id=%s AND b.policy_id=%s""",
                    (ctx.project, candidate, project.policy_id),
                )
            )
            if existing:
                raise Rejected("strategy_already_evaluated")
            metrics, passed = compare(plan)
            db.execute(
                """INSERT INTO strategy_evaluation(project_id,candidate_id,id,metrics,passed)
                VALUES (%s,%s,%s,%s,%s)""",
                (ctx.project, candidate, ctx.command_id, Jsonb(metrics), passed),
            )
            _authorize(db, ctx, grant, Scope.ADMIN)
            _audit(db, ctx, "evaluate_strategy", request, "evaluated", None)
            return ctx.command_id

    def results(self, ctx: CommandContext, evaluation: UUID) -> dict[str, Any]:
        with self._authorized(ctx, Scope.ADMIN) as (db, _, grant):
            candidate, plan, metrics, passed = _one(
                db.execute(
                    """SELECT e.candidate_id,p.plan,e.metrics,e.passed
                FROM strategy_evaluation e JOIN strategy_plan p USING(project_id,candidate_id)
                WHERE e.project_id=%s AND e.id=%s""",
                    (ctx.project, evaluation),
                )
            )
            _authorize(db, ctx, grant, Scope.ADMIN)
            return dict(candidate=str(candidate), plan=plan, metrics=metrics, passed=passed)

    @_retry_contention
    def review(
        self,
        ctx: CommandContext,
        candidate: UUID,
        assessment: Literal["pass", "fail", "inconclusive"],
    ) -> UUID:
        request = _request(ctx, "strategy_review", [candidate, assessment])
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if _recorded(db, ctx, request):
                return ctx.command_id
            plan, baseline, author = _one(
                db.execute(
                    """SELECT s.plan,s.baseline_id,s.author
                FROM strategy_plan s JOIN decision_policy p ON
                (p.project_id,p.id)=(s.project_id,s.baseline_id)
                WHERE s.project_id=%s AND s.candidate_id=%s AND p.policy_id=%s""",
                    (ctx.project, candidate, project.policy_id),
                )
            )
            if author == ctx.actor or assessment not in {"pass", "fail", "inconclusive"}:
                raise Rejected("invalid_strategy_review")
            if db.execute(
                """SELECT FROM strategy_review WHERE project_id=%s AND candidate_id=%s""",
                (ctx.project, candidate),
            ).fetchone():
                raise Rejected("already_reviewed")
            evaluation = db.execute(
                """SELECT metrics,passed FROM strategy_evaluation
                WHERE project_id=%s AND candidate_id=%s""",
                (ctx.project, candidate),
            ).fetchone()
            if evaluation is None:
                raise Rejected("strategy_evaluation_required")
            metrics, passed = evaluation
            outcome = assessment if passed else "fail"
            record = dict(
                kind="strategy_trial",
                project_ref=str(ctx.project),
                baseline_ref=str(baseline),
                candidate_ref=str(candidate),
                frozen_evaluation_ref=digest(plan),
                run_refs=[digest(run) for run in metrics],
                metrics_ref=digest(metrics),
                independent_review_ref=str(ctx.command_id),
                assessment=outcome,
            )
            db.execute(
                """INSERT INTO strategy_review(project_id,candidate_id,id,reviewer,record)
                VALUES (%s,%s,%s,%s,%s)""",
                (ctx.project, candidate, ctx.command_id, ctx.actor, Jsonb(record)),
            )
            _authorize(db, ctx, grant, Scope.ADMIN)
            _audit(db, ctx, "strategy_review", request, outcome, None)
            return ctx.command_id

    @_retry_contention
    def activate(self, ctx: CommandContext, strategy: UUID, reason: str) -> UUID:
        request = _request(ctx, "activate_strategy", [strategy, reason])
        with self._authorized(ctx, Scope.POLICY, write_project=True) as (db, project, grant):
            if prior := _replay(db, ctx, request, grant):
                return prior
            if not reason.strip() or len(reason) > 4096:
                raise Rejected("invalid_activation_reason")
            key = (ctx.project, project.policy_id)
            active = _one(
                db.execute(
                    """SELECT id FROM active_decision_policy WHERE
                project_id=%s AND policy_id=%s""",
                    key,
                )
            )[0]
            version = _one(
                db.execute(
                    """SELECT coalesce(max(version),0) FROM strategy_activation
                WHERE project_id=%s AND policy_id=%s""",
                    key,
                )
            )[0]
            if version != ctx.expected_version or active == strategy:
                raise Rejected("version_conflict")
            historical = db.execute(
                """SELECT FROM strategy_activation
                WHERE project_id=%s AND policy_id=%s AND %s IN (previous_id,strategy_id) LIMIT 1""",
                (*key, strategy),
            ).fetchone()
            trial = db.execute(
                """SELECT p.baseline_id,p.author,r.id,r.record->>'assessment',p.plan->>'candidate'
                FROM strategy_plan p JOIN strategy_review r USING(project_id,candidate_id)
                JOIN decision_policy d ON (d.project_id,d.id)=(p.project_id,p.baseline_id)
                WHERE p.project_id=%s AND d.policy_id=%s AND p.candidate_id=%s""",
                (*key, strategy),
            ).fetchone()
            if trial and (trial[1] == ctx.actor or trial[3] != "pass"):
                raise Rejected("strategy_approval_required")
            if historical is None:
                if not trial or trial[0] != active:
                    raise Rejected("strategy_approval_required")
                db.execute(
                    """INSERT INTO decision_policy(project_id,id,policy_id,revision,rotation,
                    primary_unit,low_max,middle_max,ttl_seconds,cooldown_seconds,ranker)
                    SELECT p.project_id,%s,p.policy_id,(SELECT max(revision)+1 FROM decision_policy d
                        WHERE (d.project_id,d.policy_id)=(p.project_id,p.policy_id)),p.rotation,
                        p.primary_unit,p.low_max,p.middle_max,p.ttl_seconds,p.cooldown_seconds,%s
                    FROM decision_policy p WHERE p.project_id=%s AND p.id=%s""",
                    (strategy, trial[4], ctx.project, active),
                )
            record = dict(
                kind="activation",
                project_ref=str(ctx.project),
                subject_kind="strategy",
                subject_version_ref=str(strategy),
                protocol_ref=PROTOCOL,
                stage="formal",
                approval_ref=str(ctx.command_id),
                policy_ref=str(project.policy_id),
                reason=reason,
            )
            event = _event(
                db,
                ctx,
                event_type="Strategy.ActivationChanged",
                aggregate="strategy_activation",
                entity=project.policy_id,
                version=version + 1,
                policy=project.policy_id,
                payload=dict(
                    activation=record, previous=str(active), review=str(trial[2]) if trial else None
                ),
            )
            db.execute(
                "INSERT INTO strategy_activation VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (*key, version + 1, active, strategy, event, Jsonb(record)),
            )
            permit = db.execute(
                """SELECT id,task_id,decision_ref FROM research_permit
                WHERE project_id=%s AND state='ISSUED' FOR UPDATE""",
                (ctx.project,),
            ).fetchone()
            if permit:
                _close_permit(
                    db, ctx, project.policy_id, permit[0], permit[1], "REVOKED", permit[2]
                )
            _authorize(db, ctx, grant, Scope.POLICY)
            _audit(db, ctx, "activate_strategy", request, "activated", event)
            return event
