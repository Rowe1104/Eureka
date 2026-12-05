"""Private PostgreSQL budget commands. No executor or evidence ingestion transport."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from psycopg import Connection, sql

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.execution import Claim
from eureka.dare.postgres import (
    Grant,
    PostgresAuthority,
    ProjectGate,
    _audit,
    _authorize,
    _event,
    _fence,
    _global,
    _grants,
    _one,
    _project,
    _replay,
    _request,
    _retry_contention,
)


@dataclass(frozen=True)
class Entry:
    kind: str
    effect: UUID
    amount: int
    held: int = 0
    spent: int = 0
    unknown: int = 0
    evidence: UUID | None = None


def _post(
    db: Connection, ctx: CommandContext, policy: UUID, run: UUID, account: UUID, entry: Entry
) -> UUID:
    """The caller holds the account lock. Balance, domain event and journal commit together."""
    limit, spent, held, unknown, version = _one(
        db.execute(
            """UPDATE budget_account SET spent=spent+%s,held=held+%s,unknown_held=unknown_held+%s,
               version=version+1 WHERE project_id=%s AND id=%s
           RETURNING limit_units,spent,held,unknown_held,version""",
            (entry.spent, entry.held, entry.unknown, ctx.project, account),
        )
    )
    exhausted = spent + held == limit and entry.held + entry.spent > 0
    event = _event(
        db,
        ctx,
        event_type="Budget.Exhausted" if exhausted else "Budget.Changed",
        aggregate="budget_account",
        entity=account,
        version=version,
        policy=policy,
        payload={
            "run": run,
            "account": account,
            "kind": entry.kind,
            "effect": entry.effect,
            "evidence": entry.evidence,
            "limit": limit,
            "spent": spent,
            "held": held,
            "unknown_held": unknown,
        },
    )
    db.execute(
        """INSERT INTO budget_ledger(project_id,run_id,account_id,kind,effect_id,amount,
            held_delta,spent_delta,unknown_delta,evidence_id,event_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            ctx.project,
            run,
            account,
            entry.kind,
            entry.effect,
            entry.amount,
            entry.held,
            entry.spent,
            entry.unknown,
            entry.evidence,
            event,
        ),
    )
    return event


def reservation_plan(
    db: Connection, ctx: CommandContext, task: UUID, policy: UUID, cap: UUID, *, lock: bool
) -> list[tuple[UUID, int]]:
    """Resolve the sealed permit cap and mandatory slots. No caller-supplied prices or accounts."""
    plan = db.execute(
        """SELECT domain_ref FROM cost_cap WHERE project_id=%s AND id=%s AND task_id=%s AND policy_id=%s""",
        (ctx.project, cap, task, policy),
    ).fetchone()
    if plan is None:
        raise Rejected("budget_bounds_unknown")
    (domain,) = plan
    slots = {"project_slot", "actor_slot"}
    if domain is not None:
        slots.add("domain_slot")
    rows = db.execute(
        sql.SQL("""SELECT a.id,a.kind,b.maximum,a.limit_units-a.spent-a.held FROM budget_account a
           LEFT JOIN cost_bound b ON (b.project_id,b.account_id)=(a.project_id,a.id) AND b.cap_id=%s
           WHERE a.project_id=%s AND (b.cap_id IS NOT NULL OR
             (a.kind='project_slot' AND a.scope_ref=a.project_id) OR
             (a.kind='actor_slot' AND a.scope_ref=%s) OR (a.kind='domain_slot' AND a.scope_ref=%s))
           ORDER BY a.id""")
        + sql.SQL(" FOR UPDATE OF a" if lock else ""),
        (cap, ctx.project, ctx.actor, domain),
    ).fetchall()
    if {kind for _, kind, _, _ in rows} != {"resource", *slots}:
        raise Rejected("budget_bounds_unknown")
    keys = [account for account, _, _, _ in rows]
    if (
        db.execute(
            """SELECT FROM budget_account WHERE project_id=%s AND id=ANY(%s)
           AND NOT (starts_at<=statement_timestamp() AND statement_timestamp()<ends_at) LIMIT 1""",
            (ctx.project, keys),
        ).fetchone()
        is not None
    ):
        raise Rejected("budget_window_closed")
    amounts = []
    for account, kind, maximum, available in rows:
        if kind != "resource" and maximum is not None:
            raise Rejected("invalid_cost_bound")
        amount = maximum if kind == "resource" else 1
        if amount > available:
            raise Rejected("budget_exhausted" if kind == "resource" else "concurrency_limit")
        amounts.append((account, amount))
    return amounts


def reserve_claim(db: Connection, ctx: CommandContext, claim: Claim, cap: UUID, run: UUID) -> None:
    for account, amount in reservation_plan(db, ctx, claim.task, claim.policy, cap, lock=True):
        db.execute(
            """INSERT INTO reservation(project_id,run_id,account_id,cap,remaining)
               VALUES (%s,%s,%s,%s,%s)""",
            (ctx.project, run, account, amount, amount),
        )
        _post(db, ctx, claim.policy, run, account, Entry("reserve", run, amount, held=amount))


def _balance(db: Connection, project: UUID, run: UUID, account: UUID) -> tuple[int, int, bool]:
    row = db.execute(
        """SELECT r.remaining,r.unknown_held,r.closed FROM reservation r JOIN budget_account a
           ON (a.project_id,a.id)=(r.project_id,r.account_id)
           WHERE r.project_id=%s AND r.run_id=%s AND r.account_id=%s AND a.kind='resource'
           FOR UPDATE OF a,r""",
        (project, run, account),
    ).fetchone()
    if row is None:
        raise Rejected("resource_reservation_required")
    return row[0], row[1], row[2]


def close_reservations(db: Connection, ctx: CommandContext, run: UUID, policy: UUID) -> UUID:
    """Participant in the transaction fencing a Run; release unused units, keep every unknown."""
    if (
        db.execute(
            """SELECT FROM run r JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
           WHERE r.project_id=%s AND r.id=%s AND r.state IN ('closed','reconciled')
             AND l.closed_at IS NOT NULL""",
            (ctx.project, run),
        ).fetchone()
        is None
    ):
        raise Rejected("run_not_closed")
    rows = db.execute(
        """SELECT a.id,r.remaining-r.unknown_held FROM budget_account a JOIN reservation r
           ON (r.project_id,r.account_id)=(a.project_id,a.id)
           WHERE a.project_id=%s AND r.run_id=%s AND NOT r.closed
           ORDER BY a.id FOR UPDATE OF a,r""",
        (ctx.project, run),
    ).fetchall()
    for account, unused in rows:
        db.execute(
            """UPDATE reservation SET remaining=unknown_held,closed=true
               WHERE project_id=%s AND run_id=%s AND account_id=%s""",
            (ctx.project, run, account),
        )
        _post(db, ctx, policy, run, account, Entry("release", run, unused, held=-unused))
    # A retried close returns the same first account event even after later reconciliation.
    event: UUID = _one(
        db.execute(
            """SELECT event_id FROM budget_ledger WHERE project_id=%s AND run_id=%s AND kind='release'
           ORDER BY account_id LIMIT 1""",
            (ctx.project, run),
        )
    )[0]
    return event


class PostgresBudget(PostgresAuthority):
    @contextmanager
    def _accounting(self, ctx: CommandContext) -> Iterator[tuple[Connection, ProjectGate, Grant]]:
        """Drain committed liabilities after a confirmed stop, with current governance authority."""
        with self._transaction(ctx.project, ctx.actor) as db:
            gate = _global(db)
            project = _project(db, ctx.project, exclusive=True)
            grant = _grants(db, ctx)[ctx.grant]
            _authorize(db, ctx, grant, Scope.ADMIN)
            _fence(ctx, gate, project)
            if gate.state not in ("open", "stopped") or project.state not in ("open", "paused"):
                raise Rejected("gate_closed")
            yield db, project, grant

    @_retry_contention
    def release_closed_run(self, ctx: CommandContext, run: UUID) -> UUID:
        request = _request(ctx, "release_closed_run", run)
        with self._accounting(ctx) as (db, project, grant):
            if prior := _replay(db, ctx, request, grant):
                return prior
            event = close_reservations(db, ctx, run, project.policy_id)
            _audit(db, ctx, "release_closed_run", request, "closed_run_release", event)
            return event

    @_retry_contention
    def hold_effect(
        self, ctx: CommandContext, run: UUID, account: UUID, effect: UUID, maximum: int
    ) -> UUID:
        """Record maximum exposure before a possible external effect. This sends no work."""
        request = _request(ctx, "hold_effect", [run, account, effect, maximum])
        with self._authorized(ctx, Scope.READ, write_project=True) as (db, project, grant):
            if prior := _replay(db, ctx, request, grant):
                return prior
            _authorize(db, ctx, grant, "tasks:work")
            key = (ctx.project, run, account)
            remaining, unknown, closed = _balance(db, *key)
            _authorize(db, ctx, grant, "tasks:work")
            if (
                closed
                or db.execute(
                    """SELECT FROM run r JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                   JOIN task t ON (t.project_id,t.id)=(r.project_id,r.task_id)
                   JOIN workflow w ON (w.project_id,w.id)=(t.project_id,t.workflow_id)
                   WHERE r.project_id=%s AND r.id=%s AND r.state IN ('allocated','running')
                   AND l.closed_at IS NULL AND l.expires_at>clock_timestamp()
                   AND (l.grant_id,l.actor_id,l.consent_version,l.global_generation,l.project_generation)
                      =(%s,%s,%s,%s,%s) AND t.generation=l.generation AND t.row_version=%s
                   AND t.policy_id=%s AND t.state IN ('LEASED','RUNNING') AND w.state='active'""",
                    (
                        ctx.project,
                        run,
                        ctx.grant,
                        ctx.actor,
                        ctx.consent_version,
                        ctx.global_generation,
                        ctx.project_generation,
                        ctx.expected_version,
                        project.policy_id,
                    ),
                ).fetchone()
                is None
            ):
                raise Rejected("stale_attempt")
            original = db.execute(
                """SELECT amount,event_id FROM budget_ledger WHERE project_id=%s AND run_id=%s
                   AND account_id=%s AND kind='unknown' AND effect_id=%s""",
                (*key, effect),
            ).fetchone()
            if original:
                if original[0] != maximum:
                    raise Rejected("effect_conflict")
                event: UUID = original[1]
            else:
                if type(maximum) is not int or not 0 <= maximum <= remaining - unknown:
                    raise Rejected("exposure_exceeds_reservation")
                db.execute(
                    """UPDATE reservation SET unknown_held=unknown_held+%s
                       WHERE project_id=%s AND run_id=%s AND account_id=%s""",
                    (maximum, *key),
                )
                event = _post(
                    db,
                    ctx,
                    project.policy_id,
                    run,
                    account,
                    Entry("unknown", effect, maximum, unknown=maximum),
                )
            _audit(db, ctx, "hold_effect", request, "effect_encumbered", event)
            return event

    @_retry_contention
    def reconcile(self, ctx: CommandContext, evidence: UUID) -> UUID:
        """Governance posts a preverified, immutable observation for the original reserved effect."""
        request = _request(ctx, "reconcile", evidence)
        with self._accounting(ctx) as (db, project, grant):
            if prior := _replay(db, ctx, request, grant):
                return prior
            run, account, effect, actual, outcome = _one(
                db.execute(
                    """SELECT run_id,account_id,effect_id,actual,outcome FROM meter_evidence
                   WHERE project_id=%s AND id=%s""",
                    (ctx.project, evidence),
                )
            )
            key = (ctx.project, run, account)
            _, _, closed = _balance(db, *key)
            exposure = db.execute(
                """SELECT amount FROM budget_ledger WHERE project_id=%s AND run_id=%s
                   AND account_id=%s AND effect_id=%s AND kind='unknown'""",
                (*key, effect),
            ).fetchone()
            if exposure is None or actual > exposure[0]:
                raise Rejected("unverified_exposure")
            if (
                db.execute(
                    """SELECT FROM meter_evidence WHERE project_id=%s AND run_id=%s AND account_id=%s
                   AND effect_id=%s AND (actual,outcome)<>(%s,%s) LIMIT 1""",
                    (*key, effect, actual, outcome),
                ).fetchone()
                is not None
            ):
                raise Rejected("conflicting_evidence")
            original = db.execute(
                """SELECT l.event_id FROM budget_ledger l
                   WHERE l.project_id=%s AND l.run_id=%s AND l.account_id=%s AND l.effect_id=%s
                   AND l.kind='settle'""",
                (*key, effect),
            ).fetchone()
            if original:
                event: UUID = original[0]
            else:
                maximum = exposure[0]
                debit = maximum if closed else actual
                db.execute(
                    """UPDATE reservation SET remaining=remaining-%s,unknown_held=unknown_held-%s
                       WHERE project_id=%s AND run_id=%s AND account_id=%s""",
                    (debit, maximum, *key),
                )
                event = _post(
                    db,
                    ctx,
                    project.policy_id,
                    run,
                    account,
                    Entry("settle", effect, actual, -debit, actual, -maximum, evidence),
                )
            _audit(db, ctx, "reconcile", request, "meter_evidence_verified", event)
            return event
