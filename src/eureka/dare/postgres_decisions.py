"""Private Decision job commands and the decision participant in the existing claim transaction."""

from dataclasses import replace
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.decision import Candidate, Choice, Snapshot, choose
from eureka.dare.domain.workflow import Condition, Dependency, NewNode, Revision
from eureka.dare.postgres import (
    PostgresAuthority,
    _audit,
    _authorize,
    _digest,
    _event,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.postgres_decision_pool import Pool, read_pool
from eureka.dare.postgres_research import _sources
from eureka.dare.postgres_workflow import _append_graph, _lock_head


class _InputsChanged(Exception):
    """Roll back all decision writes and read a fresh pool."""


def _ready_version(
    db: Connection, ctx: CommandContext, policy: UUID, task: UUID, reason: str
) -> int:
    version = int(
        _one(
            db.execute(
                """UPDATE task SET row_version=row_version+1,state='READY'
        WHERE project_id=%s AND id=%s AND state IN ('CREATED','READY') RETURNING row_version""",
                (ctx.project, task),
            )
        )[0]
    )
    _event(
        db,
        ctx,
        event_type="Task.Ready",
        aggregate="task",
        entity=task,
        version=version,
        policy=policy,
        payload={"reason": reason},
    )
    return version


def _bind_cap(
    db: Connection, project: UUID, task: UUID, policy: UUID, facts: dict[str, Any]
) -> UUID:
    amounts = [(a["id"], a["maximum"]) for a in facts["accounts"]]
    digest = _digest([policy, facts["template"]["domain_ref"], amounts])
    key = (project, task, digest)
    existing = db.execute(
        "SELECT cap_id FROM decision_cap WHERE project_id=%s AND task_id=%s AND digest=%s", key
    ).fetchone()
    if existing:
        return cast(UUID, existing[0])
    cap = uuid4()
    db.execute(
        "INSERT INTO cost_cap(project_id,id,task_id,policy_id,domain_ref) VALUES (%s,%s,%s,%s,%s)",
        (project, cap, task, policy, facts["template"]["domain_ref"]),
    )
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO cost_bound VALUES (%s,%s,%s,%s)",
            [(project, cap, k, n) for k, n in amounts],
        )
    db.execute("INSERT INTO decision_cap VALUES (%s,%s,%s,%s)", (*key, cap))
    return cap


def _materialize(
    db: Connection, ctx: CommandContext, policy: UUID, candidate: Candidate
) -> tuple[UUID, UUID]:
    facts = candidate["facts"]
    intent = UUID(candidate["intent"])
    pkg, binding = facts["package"], facts["template"]
    key = (ctx.project, intent)
    if facts["task"]:
        task = UUID(facts["task"])
        cap = _bind_cap(db, ctx.project, task, policy, facts)
    else:
        workflow = UUID(facts["workflow"])
        head = _lock_head(db, ctx.project, workflow)
        if not head or head.state != "active":
            raise Rejected("workflow_inactive")
        parents = tuple(
            row[0]
            for row in db.execute(
                """SELECT task_id FROM decision_task
            WHERE project_id=%s AND intent_id=ANY(%s) ORDER BY task_id""",
                (ctx.project, [UUID(k) for k in pkg["depends_on"]]),
            )
        )
        if len(parents) != len(pkg["depends_on"]):
            raise Rejected("dependencies_pending")
        task = uuid4()
        graph = Revision(
            "selected research intent",
            (NewNode(task, intent, _digest(pkg), pkg["phase"] == "formal"),),
            parents,
            tuple(Dependency(p, task, Condition.SUCCESS) for p in parents),
        )
        graph.validate()
        rev = head.head_revision + 1
        db.execute(
            "UPDATE workflow SET head_revision=%s,row_version=row_version+1 WHERE project_id=%s AND id=%s",
            (rev, ctx.project, workflow),
        )
        _append_graph(db, ctx, policy, workflow, rev, graph)
        _event(
            db,
            ctx,
            event_type="Workflow.Revised",
            aggregate="workflow",
            entity=workflow,
            version=head.row_version + 1,
            policy=policy,
            payload={"revision": rev, "intent": intent},
        )
        db.execute("INSERT INTO decision_task VALUES (%s,%s,%s)", (*key, task))
        _ready_version(db, ctx, policy, task, "dependencies_satisfied")
        cap = _bind_cap(db, ctx.project, task, policy, facts)
        with db.cursor() as cur:
            conditions = binding["conditions"]
            cur.execute(
                "INSERT INTO execution_plan VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    task,
                    intent,
                    cap,
                    pkg["template"],
                    pkg["max_runtime_seconds"],
                    pkg["max_runtime_seconds"],
                    pkg["required_capabilities"],
                    binding["capabilities"],
                    binding["controlled_only"],
                    Jsonb({k: conditions[k] for k in pkg["keep_conditions"]}),
                    Jsonb({k: conditions[k] for k in pkg["independent_conditions"]}),
                ),
            )
            cur.executemany(
                "INSERT INTO plan_bound VALUES (%s,%s,%s,%s,%s,NULL)",
                [(ctx.project, task, k, n, n) for k, n in pkg["resource_caps"].items()],
            )
            cur.execute(
                "INSERT INTO task_material VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    task,
                    binding["material_policy"],
                    binding["destination"],
                    pkg["required_data_scope"],
                    binding["schema_id"],
                ),
            )
            cur.executemany(
                "INSERT INTO task_input VALUES (%s,%s,%s,%s)",
                [(ctx.project, task, i, s["id"]) for i, s in enumerate(pkg["source_versions"])],
            )
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO executor_offer VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            [(ctx.project, g["grant"], g["consent"], task) for g in facts["executors"]],
        )
    return task, cap


def _close_permit(
    db: Connection,
    ctx: CommandContext,
    policy: UUID,
    old: UUID,
    old_task: UUID,
    closure: str,
    decision: UUID,
) -> UUID:
    db.execute(
        "UPDATE research_permit SET state=%s,version=version+1 WHERE project_id=%s AND id=%s",
        (closure, ctx.project, old),
    )
    if db.execute(
        "SELECT 1 FROM task WHERE project_id=%s AND id=%s AND state='READY'",
        (ctx.project, old_task),
    ).fetchone():
        _ready_version(db, ctx, policy, old_task, "permit_closed")
    return _event(
        db,
        ctx,
        event_type="ResearchPermit.Closed",
        aggregate="research_permit",
        entity=old,
        version=2,
        policy=policy,
        payload={"state": closure, "decision": decision, "task": old_task},
    )


def _commit(db: Connection, ctx: CommandContext, policy: UUID, pool: Pool, choice: Choice) -> UUID:
    snapshot = pool.snapshot
    decision = uuid4()
    winner = choice["winner"]
    active = db.execute(
        """SELECT id,task_id,expires_at<=clock_timestamp(),policy_id<>%s OR
        global_generation<>%s OR project_generation<>%s,intent_ref,expires_at FROM research_permit
        WHERE project_id=%s AND state='ISSUED' FOR UPDATE""",
        (policy, ctx.global_generation, ctx.project_generation, ctx.project),
    ).fetchone()
    previous_deadline = None
    if active:
        old, old_task, expired, revoked, old_intent, deadline = active
        if not expired and not revoked and str(old_intent) == winner:
            previous_deadline = deadline
        # SUPERSEDED requires a replacement in this transaction. If every candidate
        # is waiting, the stale decision guard fences consumption until DB expiry.
        closure = (
            "EXPIRED" if expired else "REVOKED" if revoked else "SUPERSEDED" if winner else None
        )
        if closure:
            _close_permit(db, ctx, policy, old, old_task, closure, decision)
    permit = next_cursor = None
    bindings = {}
    for candidate in snapshot["candidates"]:
        if candidate["intent"] == winner:
            task, cap = _materialize(db, ctx, policy, candidate)
            bindings[candidate["intent"]] = str(task)
            version = _ready_version(db, ctx, policy, task, "permit_issued")
            permit = uuid4()
            db.execute(
                """INSERT INTO research_permit(project_id,id,task_id,decision_ref,intent_ref,cost_cap_ref,
                global_generation,project_generation,policy_id,task_version,version,expires_at,state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,
                    least(clock_timestamp()+%s*interval '1 second',%s::timestamptz),'ISSUED')""",
                (
                    ctx.project,
                    permit,
                    task,
                    decision,
                    winner,
                    cap,
                    ctx.global_generation,
                    ctx.project_generation,
                    policy,
                    version,
                    pool.ttl,
                    previous_deadline,
                ),
            )
            _event(
                db,
                ctx,
                event_type="ResearchPermit.Issued",
                aggregate="research_permit",
                entity=permit,
                version=1,
                policy=policy,
                payload={"decision": decision, "task": task, "intent": winner, "cap": cap},
            )
            assert choice["position"] is not None
            next_cursor = (choice["position"] + 1) % len(snapshot["rotation"])
        elif (
            candidate["facts"]["package"]["window_event"]
            and candidate["blocked"] == "no_executor"
            and not candidate["facts"]["task"]
        ):
            task, _ = _materialize(db, ctx, policy, candidate)
            bindings[candidate["intent"]] = str(task)
    ver = pool.version + 1
    _one(
        db.execute(
            """UPDATE research_decision_head SET version=%s WHERE project_id=%s AND version=%s RETURNING version""",
            (ver, ctx.project, pool.version),
        )
    )
    event = _event(
        db,
        ctx,
        event_type="ResearchDecision.Committed",
        aggregate="research_decision",
        entity=ctx.project,
        version=ver,
        policy=policy,
        payload={
            "decision": decision,
            "strategy": snapshot["strategy"],
            "winner": winner,
            "permit": permit,
        },
    )
    guard = read_pool(db, ctx, policy).snapshot
    if any(
        (after["blocked"], after["facts"]["executors"], after["facts"]["accounts"])
        != (before["blocked"], before["facts"]["executors"], before["facts"]["accounts"])
        for before, after in zip(snapshot["candidates"], guard["candidates"], strict=True)
    ):
        raise _InputsChanged
    if permit is not None:
        sealed = db.execute(
            """SELECT a.id::text,a.window_ref::text,b.maximum FROM research_permit p JOIN cost_bound b
               ON (b.project_id,b.cap_id)=(p.project_id,p.cost_cap_ref) JOIN budget_account a
               ON (a.project_id,a.id)=(b.project_id,b.account_id)
               WHERE p.project_id=%s AND p.id=%s ORDER BY a.id""",
            (ctx.project, permit),
        ).fetchall()
        accounts = next(
            c["facts"]["accounts"] for c in guard["candidates"] if c["intent"] == winner
        )
        if sealed != [(a["id"], a["window"], a["maximum"]) for a in accounts]:
            raise _InputsChanged
    db.execute(
        "INSERT INTO decision_round VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            ctx.project,
            decision,
            ver,
            snapshot["strategy"],
            event,
            Jsonb(snapshot),
            Jsonb(choice),
            _digest(guard),
            permit,
            next_cursor,
            Jsonb(bindings),
        ),
    )
    return event


def _current_round(
    db: Connection, project: UUID, version: int, digest: str
) -> tuple[Any, ...] | None:
    return db.execute(
        """SELECT r.event_id FROM decision_round r LEFT JOIN research_permit p
        ON (p.project_id,p.id)=(r.project_id,r.permit_id)
        WHERE r.project_id=%s AND r.version=%s AND r.guard_digest=%s
        AND (p.id IS NULL OR (p.state='ISSUED' AND p.expires_at>clock_timestamp()))
        AND NOT EXISTS(SELECT FROM research_permit old WHERE old.project_id=r.project_id
          AND old.state='ISSUED' AND old.expires_at<=clock_timestamp())""",
        (project, version, digest),
    ).fetchone()


def claim_cursor(
    db: Connection, ctx: CommandContext, policy: UUID, task: UUID, permit: UUID
) -> int:
    row = db.execute(
        """SELECT r.guard_digest,r.next_cursor FROM research_decision_head h JOIN decision_round r
        USING(project_id,version) JOIN research_permit p ON (p.project_id,p.id,p.decision_ref)=(r.project_id,r.permit_id,r.id)
        WHERE h.project_id=%s AND p.task_id=%s AND p.id=%s AND r.result->>'winner'=p.intent_ref::text""",
        (ctx.project, task, permit),
    ).fetchone()
    if not row or row[0] != _digest(read_pool(db, ctx, policy).snapshot):
        raise Rejected("stale_decision")
    return int(row[1])


class PostgresDecisions(PostgresAuthority):
    @_retry_contention
    def record_observation(
        self,
        ctx: CommandContext,
        intent: UUID,
        source: UUID,
        predicates: tuple[str, ...],
        gap: str,
        urgency: str,
        *,
        duplicate: bool = False,
    ) -> UUID:
        """Append a governance-verified observation. Proposal authors cannot supply score components."""
        request = _request(
            ctx, "decision_observation", [intent, source, predicates, gap, urgency, duplicate]
        )
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if prior := _replay(db, ctx, request, grant):
                return prior
            _sources(db, ctx, (source,))
            row = _one(
                db.execute(
                    """SELECT b.outcome_actions FROM research_intent i JOIN decision_template b
                ON (b.project_id,b.template_id)=(i.project_id,(i.package->>'template')::uuid)
                WHERE i.project_id=%s AND i.id=%s""",
                    (ctx.project, intent),
                )
            )
            if (
                not set(predicates) <= row[0].keys()
                or len(predicates) > 32
                or len(set(predicates)) != len(predicates)
                or gap not in {"unknown", "control", "independent", "coverage"}
                or urgency not in {"unknown", "conflict", "confirmation"}
            ):
                raise Rejected("invalid_observation")
            revision = int(
                _one(
                    db.execute(
                        "SELECT coalesce(max(revision),0) FROM decision_observation WHERE project_id=%s AND intent_id=%s",
                        (ctx.project, intent),
                    )
                )[0]
            )
            if revision != ctx.expected_version:
                raise Rejected("version_conflict")
            event = _event(
                db,
                ctx,
                event_type="Observation.Registered",
                aggregate="decision_observation",
                entity=intent,
                version=revision + 1,
                policy=project.policy_id,
                payload={"source": source, "intent": intent},
            )
            db.execute(
                "INSERT INTO decision_observation VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ctx.project,
                    intent,
                    revision + 1,
                    source,
                    event,
                    list(predicates),
                    gap,
                    urgency,
                    duplicate,
                ),
            )
            _authorize(db, ctx, grant, Scope.ADMIN)
            _audit(db, ctx, "decision_observation", request, "registered", event)
            return event

    def run_pending(self, ctx: CommandContext) -> UUID | None:
        """Consume one durable job or reconcile clock-dependent changes on a private scan."""
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
            if not db.execute(
                """SELECT 1 FROM decision_policy WHERE project_id=%s AND policy_id=%s""",
                (ctx.project, project.policy_id),
            ).fetchone():
                # Closing an existing permit uses its issued facts, even when the
                # replacement project policy has no approved selection strategy.
                old = db.execute(
                    """SELECT id,task_id,decision_ref,CASE WHEN expires_at<=clock_timestamp()
                       THEN 'EXPIRED' ELSE 'REVOKED' END FROM research_permit
                       WHERE project_id=%s AND state='ISSUED' AND (expires_at<=clock_timestamp()
                       OR policy_id<>%s OR global_generation<>%s OR project_generation<>%s) FOR UPDATE""",
                    (ctx.project, project.policy_id, ctx.global_generation, ctx.project_generation),
                ).fetchone()
                if old is None:
                    return None
                permit, task, decision, reason = old
                event = _close_permit(db, ctx, project.policy_id, permit, task, reason, decision)
                _authorize(db, ctx, grant, Scope.ADMIN)
                _audit(
                    db, ctx, "close_permit", _request(ctx, "close_permit", permit), reason, event
                )
                return event
            job = db.execute(
                """SELECT f.event_id FROM event_followup f JOIN domain_event e
                   ON (e.project_id,e.id)=(f.project_id,f.event_id)
                   LEFT JOIN decision_wakeup w ON (w.project_id,w.source_id)=(f.project_id,f.event_id)
                   WHERE f.project_id=%s AND f.consumer='Decision' AND w.source_id IS NULL
                   ORDER BY e.occurred_at,e.id LIMIT 1""",
                (ctx.project,),
            ).fetchone()
            if not job:
                pool = read_pool(db, ctx, project.policy_id)
                if _current_round(db, ctx.project, pool.version, _digest(pool.snapshot)):
                    return None
        return self.decide(ctx, job[0] if job else None)

    @_retry_contention
    def decide(self, ctx: CommandContext, source_event: UUID | None = None) -> UUID:
        """Handle a committed Decision follow-up, or recheck the database clock on a scan."""
        request = _request(ctx, "commit_decision", source_event)
        for _ in range(3):
            with self._authorized(ctx, Scope.ADMIN) as (db, project, grant):
                if prior := _replay(db, ctx, request, grant):
                    return prior
                handled = None
                if source_event:
                    (handled,) = _one(
                        db.execute(
                            """SELECT w.event_id FROM event_followup f LEFT JOIN decision_wakeup w
                            ON (w.project_id,w.source_id)=(f.project_id,f.event_id)
                            WHERE f.project_id=%s AND f.consumer='Decision' AND f.event_id=%s""",
                            (ctx.project, source_event),
                        )
                    )
                pool = None if handled else read_pool(db, ctx, project.policy_id)
            choice = choose(pool.snapshot) if pool else None
            with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, project, grant):
                _one(
                    db.execute(
                        "SELECT FROM research_decision_head WHERE project_id=%s FOR UPDATE",
                        (ctx.project,),
                    )
                )
                if prior := _replay(db, ctx, request, grant):
                    return prior
                if source_event and (
                    delivered := db.execute(
                        """SELECT event_id FROM decision_wakeup WHERE
                    project_id=%s AND source_id=%s""",
                        (ctx.project, source_event),
                    ).fetchone()
                ):
                    _audit(db, ctx, "commit_decision", request, "event_replayed", delivered[0])
                    return cast(UUID, delivered[0])
                assert pool is not None and choice is not None
                current = read_pool(db, ctx, project.policy_id)
                digest = _digest(current.snapshot)
                latest = _current_round(db, ctx.project, current.version, digest)
                if latest:
                    event = cast(UUID, latest[0])
                elif current.version != pool.version or current.snapshot != pool.snapshot:
                    continue
                else:
                    try:
                        with db.transaction():
                            event = _commit(
                                db,
                                replace(ctx, causation_id=source_event or ctx.causation_id),
                                project.policy_id,
                                current,
                                choice,
                            )
                    except _InputsChanged:
                        continue
                if source_event:
                    db.execute(
                        "INSERT INTO decision_wakeup VALUES (%s,%s,%s)",
                        (ctx.project, source_event, event),
                    )
                _authorize(db, ctx, grant, Scope.ADMIN)
                _audit(db, ctx, "commit_decision", request, "decision_recorded", event)
                return event
        raise Rejected("decision_inputs_changed")

    def replay(self, ctx: CommandContext, decision: UUID) -> Choice:
        with self._authorized(ctx, Scope.ADMIN) as (db, _, _grant):
            snapshot, stored = _one(
                db.execute(
                    "SELECT snapshot,result FROM decision_round WHERE project_id=%s AND id=%s",
                    (ctx.project, decision),
                )
            )
            result = choose(cast(Snapshot, snapshot))
            if result != stored:
                raise Rejected("decision_replay_mismatch")
            return result

    def trace(
        self, ctx: CommandContext, proposal: UUID, decision: UUID | None = None
    ) -> dict[str, Any]:
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.READ)
            (sources,) = _one(
                db.execute(
                    """SELECT source_versions FROM research_proposal WHERE
                (project_id,id,actor_id,grant_id,consent_version)=(%s,%s,%s,%s,%s)""",
                    (ctx.project, proposal, ctx.actor, ctx.grant, ctx.consent_version),
                )
            )
            _sources(db, ctx, tuple(UUID(s["id"]) for s in sources))
            rows = db.execute(
                """SELECT r.id,r.strategy_id,r.snapshot,r.result,r.bindings FROM decision_round r
                WHERE r.project_id=%s AND EXISTS(SELECT FROM jsonb_array_elements(r.snapshot->'candidates') c
                    WHERE (c->'facts'->'proposals') ? %s)
                AND (%s::uuid IS NULL OR r.version<=(SELECT version FROM decision_round WHERE project_id=%s AND id=%s))
                ORDER BY version DESC LIMIT 2""",
                (ctx.project, str(proposal), decision, ctx.project, decision),
            ).fetchall()
            view: dict[str, Any] = dict(
                proposal_id=str(proposal),
                state="pending",
                decision_ref=None,
                previous_decision_ref=None,
                policy_ref=None,
                intents=[],
            )
            if decision and (not rows or rows[0][0] != decision):
                raise Rejected("forbidden")
            if not rows:
                return view
            key, strategy, snapshot, result, bindings = rows[0]
            view.update(
                state="decided",
                decision_ref=str(key),
                previous_decision_ref=str(rows[1][0]) if len(rows) > 1 else None,
                policy_ref=str(strategy),
            )
            for candidate in snapshot["candidates"]:
                facts = candidate["facts"]
                if str(proposal) not in facts["proposals"]:
                    continue
                intent = candidate["intent"]
                detail = dict(result["intents"][intent])
                obs = facts["observation"]
                visible = True
                if obs:
                    try:
                        _sources(db, ctx, (UUID(obs["source_id"]),))
                    except Rejected as exc:
                        if str(exc) != "material_scope":
                            raise
                        visible = False
                        detail.update(score=None, score_parts=None)
                        if detail["outcome"] != "selected":
                            detail["reason_code"] = "policy"
                task = bindings.get(intent, facts["task"])
                view["intents"].append(
                    dict(
                        intent_ref=intent,
                        **detail,
                        bounds_ref=intent if candidate["cost"] is not None else None,
                        basis_refs=[obs["source_id"]] if obs and visible else [],
                        task_refs=[str(task)] if task else [],
                    )
                )
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return view
