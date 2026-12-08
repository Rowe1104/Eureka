"""Read versioned decision inputs from the project. No offers, tasks or holds are written here."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg import Connection, sql

from eureka.dare.confirmation_store import blind_executor, formal_package
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.decision import Candidate, Snapshot
from eureka.dare.executor_resources import executor_admissions
from eureka.dare.method_store import permitted
from eureka.dare.postgres import _one
from eureka.dare.postgres_events import REGISTRY
from eureka.dare.postgres_matching import capable
from eureka.dare.postgres_materials import _allow_input
from eureka.executor_limits import input_limits


@dataclass
class Pool:
    snapshot: Snapshot
    version: int
    ttl: int


def _resources(
    db: Connection, project: UUID, family: UUID, caps: dict[str, int]
) -> tuple[list[dict[str, Any]], bool]:
    rows = db.execute(
        """SELECT id,unit_ref,scope_ref,window_ref,version,limit_units-spent-held,
            starts_at<=statement_timestamp() AND statement_timestamp()<ends_at
        FROM budget_account WHERE project_id=%s AND kind='resource' AND scope_ref IN (%s,%s)
            AND unit_ref=ANY(%s) ORDER BY id""",
        (project, project, family, list(caps)),
    ).fetchall()
    accounts = []
    seen: set[tuple[str, UUID]] = set()
    ok = bool(caps)
    for key, unit, scope, window, version, available, active in rows:
        if not active:
            continue
        ok &= (unit, scope) not in seen and available >= caps[unit]
        seen.add((unit, scope))
        accounts.append(
            dict(
                id=str(key),
                unit=unit,
                scope=str(scope),
                window=str(window),
                version=version,
                available=available,
                maximum=caps[unit],
            )
        )
    ok &= all((unit, project) in seen for unit in caps)
    # A configured family envelope cannot vanish between its windows.
    ok &= all((unit, scope) in seen for _, unit, scope, *_ in rows)
    return accounts, ok


def _executors(
    db: Connection, ctx: CommandContext, pkg: dict[str, Any], binding: dict[str, Any]
) -> tuple[list[dict[str, Any]], str | None]:
    caps = pkg["resource_caps"]
    keep, independent = pkg["keep_conditions"], pkg["independent_conditions"]
    conditions = binding["conditions"]
    if not all(isinstance(conditions.get(k), str) and conditions[k] for k in (*keep, *independent)):
        return [], "missing_input"
    keep_values = {k: conditions[k] for k in keep}
    independent_values = {k: conditions[k] for k in independent}
    sources = [UUID(s["id"]) for s in pkg["source_versions"]]
    material = db.execute(
        """SELECT id,visibility,byte_length FROM artifact_version
        WHERE project_id=%s AND id=ANY(%s) ORDER BY id""",
        (ctx.project, sources),
    ).fetchall()
    rows = db.execute(
        sql.SQL("""SELECT e.grant_id,e.consent_version,g.actor_id,e.kind,e.attestation,e.verified,e.authorized,
        e.conditions,e.runtime_limit,m.input_mode,ARRAY(SELECT artifact_id FROM grant_input i WHERE
        (i.project_id,i.grant_id,i.consent_version)=(e.project_id,e.grant_id,e.consent_version)),
        e.unit_limits,
        NOT EXISTS(SELECT FROM lease active WHERE active.project_id=g.project_id AND active.actor_id=g.actor_id
            AND active.closed_at IS NULL AND active.expires_at>clock_timestamp())
        FROM {} e JOIN grant_record g ON (g.project_id,g.id,g.consent_version)=
        (e.project_id,e.grant_id,e.consent_version) JOIN grant_material m
        ON (m.project_id,m.grant_id,m.consent_version)=(e.project_id,e.grant_id,e.consent_version)
        WHERE e.project_id=%s AND e.admission_enabled AND NOT g.pending AND g.revoked_at IS NULL
        AND g.expires_at>clock_timestamp() AND g.scopes @> ARRAY['project:read','tasks:work']
        AND g.claim_limit>(SELECT count(*) FROM lease WHERE project_id=g.project_id AND grant_id=g.id)
        AND m.policy_ref=%s AND m.destination_ref=%s AND m.input_mode=%s AND %s=ANY(m.allowed_kinds)
        ORDER BY e.grant_id""").format(executor_admissions(db)),
        (
            ctx.project,
            binding["material_policy"],
            binding["destination"],
            pkg["required_data_scope"],
            binding["kind"],
        ),
    ).fetchall()
    eligible = []
    reason = "no_executor"
    for (
        grant,
        consent,
        actor,
        kind,
        attestation,
        verified,
        allowed,
        actual,
        seconds,
        mode,
        selected,
        limits,
        idle,
    ) in rows:
        if pkg["phase"] == "formal" and (
            kind != "controlled_program" or not blind_executor(db, ctx.project, actor)
        ):
            continue
        if (
            seconds is None
            or not capable(
                kind,
                binding["controlled_only"],
                pkg["required_capabilities"],
                binding["capabilities"],
                verified,
                allowed,
                keep_values,
                independent_values,
                actual,
            )
            or any((limits or {}).get(unit, -1) < maximum for unit, maximum in caps.items())
        ):
            continue
        try:
            for key, visibility, _ in material:
                _allow_input(mode, visibility, key in selected)
        except Rejected as exc:
            if str(exc) != "material_scope":
                raise
            continue
        if len(material) != len(sources) or any(n > 4096 for _, _, n in material):
            continue
        size = input_limits(kind)
        if size and (
            len(material) > size.items or sum(n for _, _, n in material) > size.utf8_bytes
        ):
            continue
        slots = db.execute(
            """SELECT id,kind,version,limit_units-spent-held FROM budget_account WHERE project_id=%s AND
              ((kind='project_slot' AND scope_ref=project_id) OR (kind='actor_slot' AND scope_ref=%s)
              OR (kind='domain_slot' AND scope_ref=%s)) ORDER BY id""",
            (ctx.project, actor, binding["domain_ref"]),
        ).fetchall()
        if len(slots) != 2 + int(binding["domain_ref"] is not None) or any(
            n < 1 for _, _, _, n in slots
        ):
            reason = "budget"
            continue
        eligible.append(
            dict(
                grant=str(grant),
                consent=consent,
                attestation=str(attestation),
                kind=kind,
                idle=idle,
                verified=verified,
                authorized=allowed,
                conditions=actual,
                max_seconds=seconds,
                unit_limits=limits,
                slots=[[str(k), label, ver, n] for k, label, ver, n in slots],
            )
        )
    return eligible, None if eligible else reason


def _window_facts(db: Connection, project: UUID) -> dict[str, dict[str, Any]]:
    # Only emitted windows have entered the pool. Freeze the registered cell, the
    # earliest known window and any observed intent for this exact configuration.
    rows = db.execute(
        """WITH cells AS (
           SELECT d.event_id,p.goal_id,p.subject_config,p.subject_version,p.window_key,p.source_id,
                  i.id,i.recorded_at,obs.event_id AS observation
           FROM due_window d JOIN planned_window p USING(project_id,goal_id,subject_config,window_key)
           JOIN research_intent i ON i.project_id=d.project_id AND i.goal_id=d.goal_id
                AND i.package->>'window_event'=d.event_id::text
           LEFT JOIN LATERAL (SELECT o.event_id FROM decision_observation o
                WHERE o.project_id=i.project_id AND o.intent_id=i.id ORDER BY o.revision DESC LIMIT 1) obs ON true
           WHERE d.project_id=%s)
           SELECT event_id, jsonb_build_object('goal',goal_id,'configuration',subject_config,
               'version',subject_version,'window',window_key,'source',source_id,'observation',observation,
               'first_event',first_value(event_id) OVER cfg,
               'covered_by',first_value(observation) OVER
                 (PARTITION BY goal_id,subject_config,subject_version ORDER BY (observation IS NULL),recorded_at,id))
           FROM cells WINDOW cfg AS (PARTITION BY goal_id,subject_config,subject_version ORDER BY recorded_at,id)""",
        (project,),
    )
    return {str(event): facts for event, facts in rows}


def policy_pool(db: Connection, ctx: CommandContext, policy: UUID) -> Pool:
    query = """SELECT id,rotation,primary_unit,low_max,middle_max,ttl_seconds,cooldown_seconds,ranker
        FROM active_decision_policy WHERE project_id=%s AND policy_id=%s"""
    if _one(db.execute("SELECT to_regclass('active_decision_policy')"))[0] is None:
        # Deployed pre-M013 databases have only approved DEV-013 configurations.
        # Fail closed for M013 rows if its activation view is ever missing.
        query = """SELECT id,rotation,primary_unit,low_max,middle_max,ttl_seconds,cooldown_seconds,'score@1'
            FROM decision_policy p WHERE project_id=%s AND policy_id=%s AND NOT (to_jsonb(p) ? 'ranker')
            ORDER BY revision DESC LIMIT 1"""
    strategy = db.execute(query, (ctx.project, policy)).fetchone()
    if not strategy:
        raise Rejected("decision_policy_required")
    strategy_id, rotation, unit, low, middle, ttl, cooldown, ranker = strategy
    version, cursor = _one(
        db.execute(
            "SELECT version,cursor_position FROM research_decision_head WHERE project_id=%s",
            (ctx.project,),
        )
    )
    snapshot = Snapshot(
        policy=str(policy),
        global_generation=ctx.global_generation,
        project_generation=ctx.project_generation,
        strategy=str(strategy_id),
        primary_unit=unit,
        ttl_seconds=ttl,
        cooldown_seconds=cooldown,
        rotation=rotation,
        low_max=low,
        middle_max=middle,
        cursor=cursor,
        watermarks=[],
        candidates=[],
    )
    # Preserve the exact guard digest of already-issued DEV-013 permits.
    if ranker != "score@1":
        snapshot["ranker"] = ranker
    return Pool(snapshot, version, ttl)


def read_pool(db: Connection, ctx: CommandContext, policy: UUID) -> Pool:
    pool = policy_pool(db, ctx, policy)
    unit = pool.snapshot["primary_unit"]
    cooldown = pool.snapshot["cooldown_seconds"]
    rows = db.execute(
        """SELECT i.id,i.signature,i.status,i.package,i.recorded_at,
        COALESCE(gap.proposal_id,i.proposal_id),g.workflow_id,w.state,
        w.head_revision,d.task_id,t.state,t.row_version,
        to_jsonb(b) || jsonb_build_object('kind',ms.kind),to_jsonb(obs),
        (SELECT jsonb_build_object('permit',p.id,'until',p.expires_at+%s*interval '1 second',
             'executors',c->'facts'->'executors') FROM research_permit p JOIN decision_round r
             ON (r.project_id,r.permit_id)=(p.project_id,p.id) CROSS JOIN LATERAL
             jsonb_array_elements(r.snapshot->'candidates') c
             WHERE c->>'intent'=i.id::text AND p.project_id=i.project_id AND p.intent_ref=i.id AND
            (p.state='EXPIRED' OR (p.state='ISSUED' AND p.expires_at<=clock_timestamp()))
            AND clock_timestamp()<p.expires_at+%s*interval '1 second' ORDER BY p.expires_at DESC LIMIT 1),
        ARRAY(SELECT ps.proposal_id FROM proposal_step ps WHERE ps.project_id=i.project_id AND ps.intent_id=i.id ORDER BY ps.proposal_id)
        FROM research_intent i JOIN research_goal g ON (g.project_id,g.id)=(i.project_id,i.goal_id)
        LEFT JOIN research_intent gap ON (gap.project_id,gap.id)=(i.project_id,(i.package->>'method_gap')::uuid)
        JOIN workflow w ON (w.project_id,w.id)=(g.project_id,g.workflow_id)
        LEFT JOIN decision_task d ON (d.project_id,d.intent_id)=(i.project_id,i.id)
        LEFT JOIN task t ON (t.project_id,t.id)=(d.project_id,d.task_id)
        LEFT JOIN decision_template b ON b.project_id=i.project_id AND b.template_id=(i.package->>'template')::uuid
        LEFT JOIN material_schema ms ON (ms.project_id,ms.id)=(b.project_id,b.schema_id)
        LEFT JOIN LATERAL (SELECT * FROM decision_observation o WHERE o.project_id=i.project_id AND o.intent_id=i.id
                           ORDER BY revision DESC LIMIT 1) obs ON true
        WHERE i.project_id=%s ORDER BY i.id""",
        (cooldown, cooldown, ctx.project),
    ).fetchall()
    windows = _window_facts(db, ctx.project)
    states = {str(row[0]): row[10] for row in rows}
    candidates: list[Candidate] = []
    for (
        intent,
        sig,
        status,
        pkg,
        entered,
        family,
        workflow,
        wstate,
        wrev,
        task,
        state,
        tver,
        binding,
        obs,
        cooling,
        proposals,
    ) in rows:
        obs = obs or {}
        caps = pkg.get("resource_caps", {})
        accounts, budget_ok = _resources(db, ctx.project, family, caps)
        blocked = None
        grants: list[dict[str, Any]] = []
        if status != "compiled" or not binding:
            blocked = "missing_input"
        elif (
            pkg["policy"] != str(policy)
            or not permitted(db, ctx.project, pkg)
            or wstate != "active"
            or (
                pkg["phase"] == "formal"
                and (
                    not binding["controlled_only"]
                    or not formal_package(db, ctx.project, policy, pkg)
                )
            )
        ):
            blocked = "policy"
        elif obs.get("duplicate") or state not in (None, "READY"):
            blocked = "duplicate"
        elif any(states.get(key) != "ACCEPTED" for key in pkg["depends_on"]):
            blocked = "dependency"
        elif not budget_ok:
            blocked = "budget"
        else:
            grants, blocked = _executors(db, ctx, pkg, binding)
            if cooling and not blocked:
                previous = {
                    (g["grant"], g["consent"], g["attestation"]) for g in cooling["executors"]
                }
                if all((g["grant"], g["consent"], g["attestation"]) in previous for g in grants):
                    blocked = "expired"
        actions = (binding or {}).get("outcome_actions", {})
        cell = windows.get(pkg["window_event"])
        gap = obs.get("gap", "unknown")
        new_direction = gap == "coverage"
        if pkg["window_event"]:
            known = bool(cell and cell["version"] and pkg["reason"] == "uncovered_window")
            new_direction = bool(
                known
                and cell
                and cell["first_event"] == pkg["window_event"]
                and not cell["covered_by"]
            )
            if not known:
                gap = "unknown"
            elif not obs:
                gap = "coverage"
        candidates.append(
            Candidate(
                intent=str(intent),
                entered=entered.isoformat(),
                lane="challenge"
                if binding and binding["challenge"]
                else "new_direction"
                if new_direction
                else "followup",
                actions=sorted({actions[p] for p in obs.get("predicates", []) if p in actions}),
                gap=gap,
                urgency=obs.get("urgency", "unknown"),
                cost=caps.get(unit),
                blocked=blocked,
                facts=dict(
                    signature=sig,
                    package=pkg,
                    template=binding,
                    observation=obs,
                    cooldown=cooling,
                    cell=cell,
                    accounts=accounts,
                    executors=grants,
                    status=status,
                    task=str(task) if task else None,
                    task_version=tver,
                    workflow=str(workflow),
                    workflow_revision=wrev,
                    proposals=list(map(str, proposals)),
                ),
            )
        )
    marks = db.execute(
        """SELECT aggregate_type,aggregate_id,max(aggregate_version) FROM domain_event WHERE project_id=%s
        AND event_type=ANY(%s) GROUP BY aggregate_type,aggregate_id ORDER BY aggregate_type,aggregate_id""",
        (ctx.project, REGISTRY["consumers"]["Decision"]),
    ).fetchall()
    pool.snapshot["watermarks"] = [[kind, str(key), ver] for kind, key, ver in marks]
    pool.snapshot["candidates"] = candidates
    return pool
