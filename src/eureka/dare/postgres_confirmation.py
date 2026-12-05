"""Private frozen-study commands. Project locking serializes assignment, exposure and analysis."""

import hashlib
from collections.abc import Callable
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.controlled_world import quarantined
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.research import known_condition
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _digest,
    _event,
    _one,
    _request,
    _retry_contention,
)


def _snapshot(
    db: Connection, project: UUID, snapshot: UUID, *, active: bool = True
) -> tuple[dict[str, Any], dict[str, Any]]:
    row = db.execute(
        """SELECT s.archive,s.package,s.digest,p.sha256,w.protocol_id FROM frozen_snapshot s
        JOIN confirmation_protocol p ON (p.project_id,p.id)=(s.project_id,s.protocol_id)
        LEFT JOIN confirmation_withdrawal w ON (w.project_id,w.protocol_id)=(p.project_id,p.id)
        WHERE s.project_id=%s AND s.id=%s""",
        (project, snapshot),
    ).fetchone()
    if (
        not row
        or _digest([row[0], row[1]]) != row[2]
        or (active and (_digest(row[0]) != row[3] or row[4]))
    ):
        raise Rejected("invalid_snapshot")
    return row[0], row[1]


class ConfirmationMethod(Protocol):
    def validate(self, archive: dict[str, Any], package: dict[str, Any]) -> None: ...
    def truth(self, key: bytes, project: UUID, source: UUID) -> int: ...
    def analyze(self, inputs: list[dict[str, Any]], archive: dict[str, Any]) -> dict[str, Any]: ...


class PostgresConfirmation(PostgresAuthority):
    def __init__(self, conninfo: str, method: ConfirmationMethod) -> None:
        super().__init__(conninfo)
        self._method = method

    @_retry_contention
    def _write(
        self,
        ctx: CommandContext,
        duty: str,
        operation: str,
        args: object,
        apply: Callable[[Connection, UUID], tuple[UUID, UUID | None]],
    ) -> UUID:
        scope = Scope.POLICY if duty == "approve" else Scope.READ
        with self._authorized(ctx, scope, write_project=True) as (db, p, g):
            _authorize(db, ctx, g, Scope.READ)
            if not db.execute(
                """SELECT 1 FROM confirmation_role WHERE
                 (project_id,actor_id,grant_id,consent_version,duty)=(%s,%s,%s,%s,%s)""",
                (ctx.project, ctx.actor, ctx.grant, ctx.consent_version, duty),
            ).fetchone():
                raise Rejected("forbidden")
            digest = _request(ctx, operation, args)
            prior = db.execute(
                """SELECT a.request_sha256,r.result_id FROM audit a LEFT JOIN confirmation_receipt r
                USING(project_id,actor_id,command_id) WHERE a.project_id=%s AND a.actor_id=%s AND a.command_id=%s""",
                (ctx.project, ctx.actor, ctx.command_id),
            ).fetchone()
            if prior:
                if prior[0] != digest or not prior[1]:
                    raise Rejected("command_conflict")
                return cast(UUID, prior[1])
            result, event = apply(db, p.policy_id)
            db.execute(
                "INSERT INTO confirmation_receipt VALUES (%s,%s,%s,%s)",
                (ctx.project, ctx.actor, ctx.command_id, result),
            )
            _audit(db, ctx, operation, digest, duty, event)
            _authorize(db, ctx, g, scope)
            return result

    def freeze(
        self,
        ctx: CommandContext,
        basis: UUID,
        protocol: UUID,
        archive_sha256: str,
        *,
        replicates: UUID | None = None,
    ) -> UUID:
        def apply(db: Connection, policy: UUID) -> tuple[UUID, UUID]:
            row = db.execute(
                """SELECT i.package,p.archive,p.sha256 FROM research_intent i
                JOIN confirmation_protocol p ON p.project_id=i.project_id WHERE i.project_id=%s AND i.id=%s
                AND p.id=%s AND p.policy_id=%s AND i.status='freeze_required' AND NOT EXISTS(
                SELECT 1 FROM confirmation_withdrawal w WHERE (w.project_id,w.protocol_id)=(p.project_id,p.id))""",
                (ctx.project, basis, protocol, policy),
            ).fetchone()
            if not row or _digest(row[1]) != row[2] or archive_sha256 != row[2]:
                raise Rejected("invalid_confirmation_plan")
            pkg, archive, _ = row
            if (
                pkg["policy"] != str(policy)
                or pkg["phase"] != "formal"
                or pkg["snapshot"]
                or not pkg.get("method")
            ):
                raise Rejected("invalid_confirmation_basis")
            self._method.validate(archive, pkg)
            if replicates:
                parent = db.execute(
                    """SELECT s.archive FROM confirmation_analysis a JOIN frozen_snapshot s
                    ON (s.project_id,s.id)=(a.project_id,a.snapshot_id) WHERE a.project_id=%s AND a.id=%s
                    AND a.mode='formal'""",
                    (ctx.project, replicates),
                ).fetchone()
                if not parent or any(
                    parent[0]["plan"][k] != archive["plan"][k]
                    or parent[0]["objects"][parent[0]["plan"][k]]
                    != archive["objects"][archive["plan"][k]]
                    for k in (
                        "claim_ref",
                        "family_ref",
                        "comparator_ref",
                        "unit_rule_ref",
                        "effect_rule_ref",
                    )
                ):
                    raise Rejected("replication_mismatch")
                old_conditions = parent[0]["objects"][parent[0]["bindings"]["conditions"]]
                new_conditions = archive["objects"][archive["bindings"]["conditions"]]
                if (
                    old_conditions != new_conditions
                    or parent[0]["miss_credit_bp"] != archive["miss_credit_bp"]
                ):
                    raise Rejected("replication_mismatch")
            sid = uuid4()
            pkg["snapshot"] = str(sid)
            digest = _digest([archive, pkg])
            event = _event(
                db,
                ctx,
                event_type="Snapshot.Frozen",
                aggregate="snapshot",
                entity=sid,
                version=1,
                policy=policy,
                payload={"snapshot": sid, "digest": digest},
            )
            db.execute(
                """INSERT INTO frozen_snapshot(project_id,id,protocol_id,basis_id,package,archive,digest,signer,event_id,replicates)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    sid,
                    protocol,
                    basis,
                    Jsonb(pkg),
                    Jsonb(archive),
                    digest,
                    ctx.actor,
                    event,
                    replicates,
                ),
            )
            return sid, event

        return self._write(
            ctx,
            "approve",
            "freeze_confirmation",
            [basis, protocol, archive_sha256, replicates],
            apply,
        )

    def allocate(self, ctx: CommandContext, snapshot: UUID) -> UUID:
        def apply(db: Connection, policy: UUID) -> tuple[UUID, None]:
            arc, pkg = _snapshot(db, ctx.project, snapshot)
            if pkg["policy"] != str(policy):
                raise Rejected("stale_policy")
            self._method.validate(arc, pkg)
            existing = db.execute(
                "SELECT id FROM confirmation_batch WHERE project_id=%s AND snapshot_id=%s",
                (ctx.project, snapshot),
            ).fetchone()
            if existing:
                return existing[0], None
            batch = uuid4()
            roster = arc["objects"][arc["plan"]["sampling_plan_ref"]]
            db.execute(
                "INSERT INTO confirmation_batch(project_id,id,snapshot_id) VALUES (%s,%s,%s)",
                (ctx.project, batch, snapshot),
            )
            with db.cursor() as cur:
                cur.executemany(
                    "INSERT INTO confirmation_sample VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    [
                        (ctx.project, uuid4(), batch, i, arm, r["unit"], r["source"])
                        for i, r in enumerate(roster)
                        for arm in ("control", "candidate")
                    ],
                )
            db.execute(
                "INSERT INTO intent_freeze VALUES (%s,%s,%s,%s,%s,%s)",
                (ctx.project, snapshot, pkg["goal"], _digest(pkg), batch, uuid4()),
            )
            return batch, None

        return self._write(ctx, "generate", "allocate_confirmation", snapshot, apply)

    def expose(
        self, ctx: CommandContext, source: UUID, unit: UUID | None, viewer: UUID, purpose: str
    ) -> UUID:
        def apply(db: Connection, policy: UUID) -> tuple[UUID, None]:
            if purpose not in ("selection", "truth"):
                raise Rejected("invalid_exposure")
            if not db.execute(
                "SELECT 1 FROM grant_record WHERE project_id=%s AND actor_id=%s LIMIT 1",
                (ctx.project, viewer),
            ).fetchone():
                raise Rejected("forbidden")
            key = uuid4()
            db.execute(
                "INSERT INTO sample_exposure(project_id,id,source_id,unit_id,actor_id,purpose) VALUES (%s,%s,%s,%s,%s,%s)",
                (ctx.project, key, source, unit, viewer, purpose),
            )
            return key, None

        return self._write(
            ctx, "generate", "record_exposure", [source, unit, viewer, purpose], apply
        )

    def score(self, ctx: CommandContext, batch: UUID, *, truth_key: bytes) -> UUID:
        def apply(db: Connection, policy: UUID) -> tuple[UUID, None]:
            (sid,) = _one(
                db.execute(
                    "SELECT snapshot_id FROM confirmation_batch WHERE project_id=%s AND id=%s",
                    (ctx.project, batch),
                )
            )
            arc, pkg = _snapshot(db, ctx.project, sid)
            self._method.validate(arc, pkg)
            if (
                pkg["policy"] != str(policy)
                or len(truth_key) < 32
                or hashlib.sha256(truth_key).hexdigest() != arc["key_sha256"]
            ):
                raise Rejected("scoring_authority")
            if db.execute(
                "SELECT 1 FROM confirmation_scores WHERE project_id=%s AND batch_id=%s",
                (ctx.project, batch),
            ).fetchone():
                return batch, None
            rows = db.execute(
                """SELECT a.ordinal,a.arm,a.id,a.source_id,a.unit_id,x.session_id,s.run_id,
                    z.id,z.delta,tr.completed,tr.reason,x.factors,e.attestation,
                    ARRAY(SELECT b.session_id::text FROM sample_session b JOIN run rr ON (rr.project_id,rr.id)=(b.project_id,b.run_id)
                        WHERE (b.project_id,b.sample_id)=(a.project_id,a.id) ORDER BY rr.attempt_no),ad.reason
                FROM confirmation_sample a JOIN confirmation_admission ad USING(project_id,id)
                LEFT JOIN LATERAL (SELECT b.* FROM sample_session b JOIN run rr
                    ON (rr.project_id,rr.id)=(b.project_id,b.run_id) WHERE (b.project_id,b.sample_id)=(a.project_id,a.id)
                    ORDER BY rr.attempt_no DESC LIMIT 1) x ON true
                LEFT JOIN sample_terminal tr ON (tr.project_id,tr.session_id)=(x.project_id,x.session_id)
                LEFT JOIN experiment_session s ON (s.project_id,s.id)=(x.project_id,x.session_id)
                LEFT JOIN run_executor e ON (e.project_id,e.run_id)=(s.project_id,s.run_id)
                LEFT JOIN experiment_action z ON (z.project_id,z.session_id)=(x.project_id,x.session_id)
                    AND z.state='COMMITTED' AND z.seq=1
                WHERE a.project_id=%s AND a.batch_id=%s ORDER BY a.ordinal,a.arm DESC""",
                (ctx.project, batch),
            ).fetchall()
            terminal = db.execute(
                """SELECT t.state FROM decision_task d JOIN research_intent i
                ON (i.project_id,i.id)=(d.project_id,d.intent_id) JOIN task t
                ON (t.project_id,t.id)=(d.project_id,d.task_id) WHERE d.project_id=%s AND i.package->>'batch'=%s
                AND t.state IN ('SUBMITTED','VALIDATING','ACCEPTED','REJECTED','FAILED','CANCELLED')""",
                (ctx.project, str(batch)),
            ).fetchone()
            if not rows or (any(r[9] is None and r[-1] is None for r in rows) and not terminal):
                raise Rejected("fixed_sample_pending")
            team, grader = _one(
                db.execute(
                    "SELECT team,implementation FROM confirmation_role WHERE project_id=%s AND actor_id=%s",
                    (ctx.project, ctx.actor),
                )
            )
            inputs = []
            roster = arc["objects"][arc["plan"]["sampling_plan_ref"]]
            requirements = arc["objects"][arc["bindings"]["conditions"]]
            parent = db.execute(
                """SELECT a.inputs FROM frozen_snapshot f JOIN confirmation_analysis a
                ON (a.project_id,a.id)=(f.project_id,f.replicates) WHERE f.project_id=%s AND f.id=%s""",
                (ctx.project, sid),
            ).fetchone()
            for (
                i,
                arm,
                sample,
                source,
                unit,
                session,
                run,
                action,
                delta,
                complete,
                stop,
                factors,
                attestation,
                attempts,
                admission,
            ) in rows:
                actual = {
                    **(factors or {}),
                    "data": str(unit) if unit else None,
                    "grader": arc["implementation_sha256"],
                    "scorer_attestation": grader,
                    "scoring_team": team,
                }
                ref = roster[i]
                changed = _condition_differences(requirements, actual)
                reason = None
                if admission:
                    reason = admission
                elif not complete or not action:
                    reason = "missing" if complete is None else "incomplete"
                elif not unit or ref["history"] != "sealed":
                    reason = "unverified_source"
                elif any(quarantined(db, ctx.project, UUID(s)) for s in attempts):
                    reason = "world_quarantined"
                elif changed:
                    reason = "frozen_condition_unmet"
                elif any(
                    not known_condition(actual.get(k))
                    or not known_condition(reference.get(k))
                    or actual[k].strip() == reference[k].strip()
                    for reference in [
                        ref["factors"],
                        *([r["factors"] for r in parent[0]] if parent else []),
                    ]
                    for k in requirements["independent"]
                ):
                    reason = "independence_unverified"
                inputs.append(
                    dict(
                        ordinal=i,
                        arm=arm,
                        sample=str(sample),
                        source=str(source),
                        unit=str(unit) if unit else None,
                        session=str(session) if session else None,
                        run=str(run) if run else None,
                        action=str(action) if action else None,
                        terminal=stop or (terminal[0] if terminal else None),
                        factors=actual,
                        condition_differences=changed,
                        reference=ref["factors"],
                        attestation=str(attestation) if attestation else None,
                        attempts=attempts,
                        reason=reason,
                        hit=int(delta == self._method.truth(truth_key, ctx.project, unit or source))
                        if action
                        else None,
                    )
                )
                db.execute(
                    "INSERT INTO sample_exposure VALUES (%s,%s,%s,%s,%s,'scoring')",
                    (ctx.project, uuid4(), source, unit, ctx.actor),
                )
            db.execute(
                "INSERT INTO confirmation_scores(project_id,batch_id,scorer,inputs) VALUES (%s,%s,%s,%s)",
                (ctx.project, batch, ctx.actor, Jsonb(inputs)),
            )
            return batch, None

        return self._write(ctx, "score", "score_confirmation", batch, apply)

    def analyze(
        self,
        ctx: CommandContext,
        batch: UUID,
        *,
        prior: UUID | None = None,
        rules: UUID | None = None,
    ) -> UUID:
        def apply(db: Connection, policy: UUID) -> tuple[UUID, UUID | None]:
            original, inputs = _one(
                db.execute(
                    """SELECT b.snapshot_id,s.inputs FROM confirmation_scores s
                JOIN confirmation_batch b ON (b.project_id,b.id)=(s.project_id,s.batch_id)
                WHERE s.project_id=%s AND b.id=%s""",
                    (ctx.project, batch),
                )
            )
            sid = rules or original
            arc, pkg = _snapshot(db, ctx.project, sid, active=prior is None)
            if prior is None and (rules or pkg["policy"] != str(policy)):
                raise Rejected("post_hoc_requires_original")
            mode = "formal"
            old = None
            if prior:
                previous, inputs, old = _one(
                    db.execute(
                        """SELECT snapshot_id,inputs,report FROM confirmation_analysis
                    WHERE project_id=%s AND id=%s AND batch_id=%s""",
                        (ctx.project, prior, batch),
                    )
                )
                sid = rules or previous
                arc, pkg = _snapshot(db, ctx.project, sid, active=False)
                base, base_pkg = _snapshot(db, ctx.project, original, active=False)
                # Re-evaluation reuses the sealed scores only for compatible scoring and pairing.
                if (
                    pkg["goal"] != base_pkg["goal"]
                    or arc["key_sha256"] != base["key_sha256"]
                    or any(
                        arc["objects"][arc["plan"][k]] != base["objects"][base["plan"][k]]
                        for k in ("claim_ref", "unit_rule_ref", "comparator_ref")
                    )
                    or any(
                        arc["objects"][arc["bindings"][k]] != base["objects"][base["bindings"][k]]
                        for k in ("generator", "scorer", "plugin")
                    )
                ):
                    raise Rejected("incompatible_scores")
                mode = "recompute" if sid == previous else "post_hoc"
            else:
                existing = db.execute(
                    "SELECT id FROM confirmation_analysis WHERE project_id=%s AND batch_id=%s AND mode='formal'",
                    (ctx.project, batch),
                ).fetchone()
                if existing:
                    return existing[0], None
                _classify(
                    db, ctx.project, batch, inputs, arc["objects"][arc["bindings"]["conditions"]]
                )
            self._method.validate(arc, pkg)
            report = self._method.analyze(inputs, arc)
            valid = {r["unit"]: r["source"] for r in inputs if r["reason"] is None}
            report["new_units"] = 0 if prior else len(valid)
            if old:
                report.update(cost=old["cost"], elapsed_seconds=old["elapsed_seconds"])
            else:
                costs = db.execute(
                    """SELECT a.unit_ref,sum(l.spent_delta),sum(l.unknown_delta)
                    FROM budget_ledger l JOIN budget_account a ON (a.project_id,a.id)=(l.project_id,l.account_id)
                    JOIN run r ON (r.project_id,r.id)=(l.project_id,l.run_id)
                    JOIN decision_task d ON (d.project_id,d.task_id)=(r.project_id,r.task_id)
                    JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
                    WHERE i.project_id=%s AND i.package->>'batch'=%s AND a.kind='resource'
                    AND a.scope_ref=a.project_id GROUP BY a.unit_ref ORDER BY a.unit_ref""",
                    (ctx.project, str(batch)),
                ).fetchall()
                report["cost"] = {u: {"settled": int(s), "unknown": int(n)} for u, s, n in costs}
                (elapsed,) = _one(
                    db.execute(
                        """SELECT extract(epoch FROM clock_timestamp()-f.frozen_at)
                    FROM frozen_snapshot f WHERE project_id=%s AND id=%s""",
                        (ctx.project, sid),
                    )
                )
                report["elapsed_seconds"] = float(elapsed)
            tol = arc["objects"][arc["plan"]["effect_rule_ref"]]["tolerance_bp"] / 10000
            diff = (
                report["effect"] - old["effect"]
                if old and report["effect"] is not None and old["effect"] is not None
                else None
            )
            report.update(
                difference=diff,
                tolerance=tol,
                within_tolerance=abs(diff) <= tol if diff is not None else None,
            )
            key = uuid4()
            event = _event(
                db,
                ctx,
                event_type="Analysis.Recorded",
                aggregate="analysis",
                entity=key,
                version=1,
                policy=policy,
                payload={"batch": batch, "snapshot": sid, "mode": mode, "prior": prior},
            )
            db.execute(
                """INSERT INTO confirmation_analysis(project_id,id,batch_id,snapshot_id,prior_id,mode,inputs,report,analyst)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    key,
                    batch,
                    sid,
                    prior,
                    mode,
                    Jsonb(inputs),
                    Jsonb(report),
                    ctx.actor,
                ),
            )
            if not prior:
                with db.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO confirmed_unit VALUES (%s,%s,%s,%s)",
                        [(ctx.project, u, key, s) for u, s in valid.items()],
                    )
            return key, event

        return self._write(ctx, "analyze", "analyze_confirmation", [batch, prior, rules], apply)

    def analysis_record(self, ctx: CommandContext, analysis: UUID) -> dict[str, Any]:
        """Read an exact analysis version through its project and scientific-role policies."""
        with self._authorized(ctx, Scope.READ) as (db, _, _grant):
            row = _one(
                db.execute(
                    """SELECT batch_id,snapshot_id,prior_id,mode,inputs,report FROM confirmation_analysis
              WHERE project_id=%s AND id=%s AND EXISTS (SELECT FROM confirmation_role WHERE project_id=%s AND
              (actor_id,grant_id,consent_version)=(%s,%s,%s))""",
                    (ctx.project, analysis, ctx.project, ctx.actor, ctx.grant, ctx.consent_version),
                )
            )
            db.execute(
                """INSERT INTO analysis_access(project_id,id,analysis_id,viewer,grant_id,consent_version)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                (ctx.project, uuid4(), analysis, ctx.actor, ctx.grant, ctx.consent_version),
            )
            return dict(
                batch=row[0],
                snapshot=row[1],
                prior=row[2],
                mode=row[3],
                inputs=row[4],
                report=row[5],
            )


def _condition_differences(requirements: dict[str, Any], actual: dict[str, Any]) -> dict[str, Any]:
    return {
        k: {"expected": v, "observed": actual.get(k)}
        for k, v in requirements.items()
        if k != "independent"
        and k not in requirements["independent"]
        and (not known_condition(v) or not known_condition(actual.get(k)) or actual.get(k) != v)
    }


def _classify(
    db: Connection,
    project: UUID,
    batch: UUID,
    inputs: list[dict[str, Any]],
    requirements: dict[str, Any],
) -> None:
    admission: dict[str, str | None] = dict(
        db.execute(
            "SELECT id::text,reason FROM confirmation_admission WHERE project_id=%s AND batch_id=%s",
            (project, batch),
        ).fetchall()
    )
    for left, right in zip(inputs[::2], inputs[1::2], strict=True):
        for row in (left, right):
            row["reason"] = row["reason"] or admission[row["sample"]]
            changes = _condition_differences(requirements, row["factors"])
            if changes:
                row["condition_differences"] = changes
                row["reason"] = row["reason"] or "frozen_condition_unmet"
            if not row["reason"] and any(
                quarantined(db, project, UUID(s)) for s in row["attempts"]
            ):
                row["reason"] = "world_quarantined"
        if left["reason"] or right["reason"]:
            for row in (left, right):
                row["reason"] = row["reason"] or "incomplete_pair"
