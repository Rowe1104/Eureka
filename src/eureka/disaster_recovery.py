"""Retire the old writer, restore a paired snapshot in isolation and reconcile refusals."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import psycopg
from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import Denial, Rejected
from eureka.dare.domain.workflow import WorkflowState, check_control
from eureka.dare.postgres import _bytes, _one
from eureka.dare.postgres_events import _validate
from eureka.deny_ledger import Entry, IndependentLedger, reconcile_inventory
from eureka.paired_backup import (
    Pair,
    load_database,
    references,
    restore_objects,
    verify_object_access,
    watermark,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def restrictions(db: Connection) -> str:
    """A restriction outside the journal's supported commands requires manual reconciliation."""
    rows = db.execute("""SELECT to_jsonb(k)::text FROM knowledge_retraction k
        UNION ALL SELECT to_jsonb(w)::text FROM confirmation_withdrawal w
        UNION ALL SELECT to_jsonb(a)::text FROM research_append a WHERE operation='withdraw'
        UNION ALL SELECT to_jsonb(h)::text FROM method_history h WHERE state IN ('REVOKED','REJECTED')
        UNION ALL SELECT to_jsonb(r)::text FROM publication_release r WHERE replaces IS NOT NULL
        UNION ALL SELECT to_jsonb(l)::text FROM budget_ledger l
        UNION ALL SELECT to_jsonb(x)::text FROM experiment_action x
        UNION ALL SELECT to_jsonb(d)::text FROM action_dispatch d
        ORDER BY 1""").fetchall()
    return hashlib.sha256(_bytes(rows)).hexdigest()


# Keep original identities, bytes and timestamps for restrictions confirmed after the snapshot.
# Approval records remain evidence; applying a historical resume never opens the recovered gate.
# The event worker requires each aggregate predecessor. Causation may refer to another stream.
_CONTROL_EVENTS = """WITH RECURSIVE needed(id) AS (
    (SELECT id FROM domain_event WHERE event_type IN ('GlobalGate.Changed','Project.Paused',
        'Project.Resumed','Authorization.Revoked','Publication.Withdrawn')
     UNION SELECT causation_id FROM deny_pending WHERE causation_id IS NOT NULL
     UNION SELECT causation_id FROM publication_withdrawal WHERE causation_id IS NOT NULL)
    UNION SELECT p.id FROM needed n JOIN domain_event e ON e.id=n.id JOIN domain_event p
      ON p.id=e.causation_id OR ((p.project_id,p.aggregate_type,p.aggregate_id)=
        (e.project_id,e.aggregate_type,e.aggregate_id) AND p.aggregate_version=e.aggregate_version-1)
) SELECT id FROM needed"""
_CONTROL_TABLES = {
    "domain_event": f"id IN ({_CONTROL_EVENTS})",
    "resume_approval": "true",
    "deny_confirmation": "true",
    "publication_confirmation": "true",
    "audit": "operation IN ('deny_pending','deny_confirmed','resume_all','resume_project') "
    + f"OR event_id IN ({_CONTROL_EVENTS})",
    "outbox": f"destination='domain' AND event_id IN ({_CONTROL_EVENTS})",
}


def control_history(db: Connection) -> dict[str, list[dict[str, object]]]:
    result = {}
    for table, predicate in _CONTROL_TABLES.items():
        query = sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE {} ORDER BY to_jsonb(t)::text").format(
            sql.Identifier(table), sql.SQL(predicate)
        )
        result[table] = [record for (record,) in db.execute(query)]
    return result


def control_identities(db: Connection) -> dict[str, list[dict[str, object]]]:
    """Capture foreign-key provenance for control commands issued after the backup."""
    grant_ids = f"""SELECT grant_id FROM deny_pending UNION SELECT grant_id FROM publication_withdrawal
        UNION SELECT r.review_grant FROM publication_review r JOIN publication_withdrawal w
            ON (w.project_id,w.review_id)=(r.project_id,r.id)
        UNION SELECT grant_id FROM resume_approval UNION SELECT grant_id FROM audit
        WHERE {_CONTROL_TABLES["audit"]}"""
    grants = sql.SQL("SELECT * FROM grant_record WHERE id IN ({})").format(sql.SQL(grant_ids))
    agents = sql.SQL("SELECT * FROM agent WHERE id IN (SELECT agent_id FROM grants)")
    actors = sql.SQL("""SELECT * FROM actor WHERE id IN (SELECT actor_id FROM grants UNION
        SELECT grantor_id FROM grants UNION SELECT owner_id FROM agents UNION
        SELECT actor_ref FROM domain_event WHERE {})""").format(
        sql.SQL(_CONTROL_TABLES["domain_event"])
    )
    result = {}
    for table, query in (
        ("actor", actors),
        ("agent", sql.SQL("SELECT * FROM agents")),
        ("grant_record", sql.SQL("SELECT * FROM grants")),
    ):
        statement = sql.SQL(
            "WITH grants AS ({}), agents AS ({}) SELECT to_jsonb(t) FROM ({}) t ORDER BY t.id"
        ).format(grants, agents, query)
        result[table] = [record for (record,) in db.execute(statement)]
    return result


def restore_control_identities(db: Connection, records: object, at: str) -> None:
    if not isinstance(records, dict) or records.keys() != {"actor", "agent", "grant_record"}:
        raise Rejected("incident_mismatch")
    projects = {str(row[0]) for row in db.execute("SELECT id FROM project")}
    for table in ("actor", "agent", "grant_record"):
        rows = records[table]
        if table == "actor":
            rows = [dict(row, may_create_project=False, may_stop_all=False) for row in rows]
        if table == "grant_record":
            rows = [
                dict(row, revoked_at=row["revoked_at"] or at)
                for row in rows
                if row["project_id"] in projects
            ]
        name = sql.Identifier(table)
        db.execute(
            sql.SQL(
                "INSERT INTO {} SELECT * FROM jsonb_populate_recordset(NULL::{},%s) ON CONFLICT (id) DO NOTHING"
            ).format(name, name),
            (Jsonb(rows),),
        )


def reconcile_causal_state(
    db: Connection, events: list[dict[str, object]], denials: tuple[Entry, ...]
) -> None:
    """Import only events whose resulting authoritative state can also be reconciled."""
    new = db.execute(
        """SELECT e.project_id,e.aggregate_type,e.aggregate_id,e.aggregate_version,
                convert_from(e.payload_bytes,'UTF8')::jsonb
            FROM jsonb_populate_recordset(NULL::domain_event,%s) e
            WHERE NOT EXISTS(SELECT FROM domain_event old WHERE old.id=e.id)
            ORDER BY e.project_id,e.aggregate_type,e.aggregate_id,e.aggregate_version""",
        (Jsonb(events),),
    )
    protected = {
        (e.project, "authorization" if e.kind == Denial.REVOKE else "publication", e.target)
        for e in denials
        if e.kind in (Denial.REVOKE, Denial.WITHDRAW_PUBLICATION)
    }
    for project, aggregate, entity, version, payload in new.fetchall():
        if aggregate in ("global_gate", "project") or (project, aggregate, entity) in protected:
            # These control streams are reconciled by the denial ledger and authenticated seal.
            continue
        if aggregate != "workflow" or set(payload) != {"state", "revision"}:
            raise Rejected("causal_state_requires_reconciliation")
        head = db.execute(
            """SELECT state FROM workflow WHERE project_id=%s AND id=%s
            AND row_version=%s AND head_revision=%s FOR UPDATE""",
            (project, entity, version - 1, payload["revision"]),
        ).fetchone()
        if head is None:
            raise Rejected("causal_state_requires_reconciliation")
        check_control(WorkflowState(head[0]), WorkflowState(payload["state"]))
        db.execute(
            "UPDATE workflow SET state=%s,row_version=%s WHERE project_id=%s AND id=%s",
            (payload["state"], version, project, entity),
        )


def import_controls(
    db: Connection, records: object, *, events: bool, denials: tuple[Entry, ...] = ()
) -> None:
    if not isinstance(records, dict) or records.keys() != _CONTROL_TABLES.keys():
        raise Rejected("incident_mismatch")
    absent = {str(row[0]) for row in db.execute("SELECT id FROM absent_denial")}
    projects = {str(row[0]) for row in db.execute("SELECT id FROM project")}
    for table in _CONTROL_TABLES:
        if (table == "domain_event") != events:
            continue
        rows = [
            row
            for row in records[table]
            if row["project_id"] in projects
            and row.get("command_id") not in absent
            and row.get("deny_id") not in absent
            and (table != "publication_confirmation" or row["id"] not in absent)
        ]
        if table == "domain_event":
            reconcile_causal_state(db, rows, denials)
        if table == "outbox":
            rows = [
                dict(
                    row,
                    attempts=0,
                    delivered_at=None,
                    leased_until=None,
                    lease_token=None,
                    last_error=None,
                    terminal_reason=None,
                    available_at="epoch",
                )
                for row in rows
            ]
        name = sql.Identifier(table)
        db.execute(
            sql.SQL(
                "INSERT INTO {} SELECT * FROM jsonb_populate_recordset(NULL::{},%s) ON CONFLICT DO NOTHING"
            ).format(name, name),
            (Jsonb(rows),),
        )
        # Snapshot delivery status is deliberately retained for existing Outbox rows.
        if (
            table != "outbox"
            and db.execute(
                sql.SQL(
                    "SELECT FROM jsonb_populate_recordset(NULL::{},%s) t "
                    "WHERE NOT EXISTS (SELECT FROM {} h WHERE to_jsonb(h)=to_jsonb(t)) LIMIT 1"
                ).format(name, name),
                (Jsonb(rows),),
            ).fetchone()
        ):
            raise Rejected("control_history_mismatch")


def retire(source: str, ledger: IndependentLedger) -> UUID:
    """Use the closed primary or its final WAL-recovered copy, never infer missing refusals."""
    history = ledger.history()
    with psycopg.connect(source) as db:
        state, generation = _one(db.execute("SELECT state,generation FROM global_gate FOR UPDATE"))
        lineage, epoch, phase, incident = _one(
            db.execute("SELECT lineage,epoch,phase,incident FROM recovery_control FOR UPDATE")
        )
        if (
            state != "stopped"
            or lineage != history.lineage
            or phase not in ("live", "verified", "retired")
        ):
            raise Rejected("retirement_requires_stop")
        reconcile_inventory(db, history)
        if phase != "retired":
            incident = uuid4()
            db.execute(
                """UPDATE recovery_control SET phase='retired',incident=%s,
                verified_at=clock_timestamp()""",
                (incident,),
            )
        (at,) = _one(db.execute("SELECT verified_at FROM recovery_control"))
        packet = dict(
            incident=incident,
            lineage=lineage,
            tip=history.tip,
            generation=generation,
            restrictions=restrictions(db),
            policies=dict(db.execute("SELECT id::text,policy_id::text FROM project").fetchall()),
            controls=control_history(db),
            identities=control_identities(db),
            project_generations=dict(
                db.execute("SELECT id::text,generation FROM project").fetchall()
            ),
            at=at.isoformat(),
        )
    ledger.seal_incident(incident, epoch, packet)
    return UUID(str(incident))


def restore_withdrawn_review(db: Connection, entry: Entry) -> None:
    review = entry.record.get("withdrawn_review")
    if not isinstance(review, dict) or (review["project_id"], review["id"]) != (
        str(entry.project),
        str(entry.target),
    ):
        raise Rejected("withdrawal_subject_mismatch")
    if (
        db.execute(
            "SELECT FROM evidence_judgment WHERE project_id=%s AND id=%s",
            (entry.project, review["judgment_id"]),
        ).fetchone()
        is None
    ):
        return
    created = db.execute(
        """INSERT INTO publication_review OVERRIDING SYSTEM VALUE
        SELECT * FROM jsonb_populate_record(NULL::publication_review,%s)
        ON CONFLICT(project_id,id) DO NOTHING RETURNING seq""",
        (Jsonb(review),),
    ).fetchone()
    if created:
        db.execute(
            """SELECT setval(pg_get_serial_sequence('publication_review','seq'),
            greatest(%s,pg_sequence_last_value(pg_get_serial_sequence('publication_review','seq')::regclass)))""",
            (created[0],),
        )
    if (
        db.execute(
            "SELECT FROM publication_review r WHERE to_jsonb(r)=%s", (Jsonb(review),)
        ).fetchone()
        is None
    ):
        raise Rejected("withdrawal_subject_mismatch")


def reapply(db: Connection, entry: Entry) -> None:
    missing_project = (
        db.execute("SELECT id FROM project WHERE id=%s", (entry.project,)).fetchone() is None
    )
    if entry.kind == Denial.WITHDRAW_PUBLICATION and not missing_project:
        restore_withdrawn_review(db, entry)
    missing_target = False
    if entry.kind in (Denial.REVOKE, Denial.WITHDRAW_PUBLICATION):
        relation = sql.Identifier(
            "grant_record" if entry.kind == Denial.REVOKE else "publication_review"
        )
        missing_target = (
            db.execute(
                sql.SQL("SELECT FROM {} WHERE project_id=%s AND id=%s").format(relation),
                (entry.project, entry.target),
            ).fetchone()
            is None
        )
    if missing_project or missing_target:
        db.execute(
            "INSERT INTO absent_denial VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                entry.id,
                entry.project,
                entry.kind,
                entry.target,
                entry.digest,
                entry.receipt,
                Jsonb(entry.record),
                missing_project,
            ),
        )
        return
    publication = entry.kind == Denial.WITHDRAW_PUBLICATION
    table = sql.Identifier("publication_withdrawal" if publication else "deny_pending")
    db.execute(
        sql.SQL("INSERT INTO {} SELECT * FROM jsonb_populate_record(NULL::{},%s)").format(
            table, table
        ),
        (Jsonb(entry.record),),
    )
    if entry.kind == Denial.REVOKE:
        _one(
            db.execute(
                """UPDATE grant_record SET pending=false,revoked_at=%s,row_version=%s
            WHERE project_id=%s AND id=%s AND row_version<=%s RETURNING id""",
                (
                    entry.record["recorded_at"],
                    entry.version,
                    entry.project,
                    entry.target,
                    entry.version,
                ),
            )
        )
    elif entry.kind == Denial.PAUSE:
        _one(
            db.execute(
                """UPDATE project SET state='paused',generation=greatest(generation,%s)
            WHERE id=%s RETURNING id""",
                (entry.version, entry.project),
            )
        )
    # Withdrawal reads consult publication_withdrawal synchronously. The global gate remains
    # closed throughout and receives a new generation above the terminal writer's generation.


def rebuild(db: Connection, epoch: UUID) -> None:
    """Recreate read heads from the exact frozen event set without dispatching business work."""
    namespace = "projection:" + epoch.hex
    db.execute("INSERT INTO projection_rebuild SELECT id,%s FROM project", (epoch,))
    for (envelope,) in db.execute("SELECT envelope FROM event_envelope"):
        _validate(envelope)
    db.execute(
        """INSERT INTO event_inbox(project_id,namespace,consumer,event_id)
      SELECT project_id,%s,'Projection',id FROM domain_event""",
        (namespace,),
    )
    db.execute(
        """INSERT INTO event_projection(project_id,namespace,aggregate_type,aggregate_id,version,event_id)
      SELECT DISTINCT ON (project_id,aggregate_type,aggregate_id) project_id,%s,aggregate_type,aggregate_id,
        aggregate_version,id FROM domain_event ORDER BY project_id,aggregate_type,aggregate_id,aggregate_version DESC""",
        (namespace,),
    )


def recover(
    pair: Pair,
    target: str,
    objects: S3Client,
    ledger: IndependentLedger,
    incident: UUID,
    *,
    material_reader: S3Client,
) -> dict[str, object]:
    manifest = json.loads(pair.read("manifest"))
    history = ledger.history()
    with psycopg.connect(ledger.vault) as vault:
        seal = ledger.incident_packet(vault, incident)
    count = manifest["entries"]
    if (
        manifest["pair"] != str(pair.id)
        or manifest["lineage"] != str(history.lineage)
        or not 0 <= count <= len(history.entries)
        or seal["tip"] != history.tip
        or manifest["tip"] != (history.entries[count - 1].tip if count else str(history.lineage))
    ):
        raise Rejected("pair_ledger_mismatch")
    dump = pair.read("database")
    if hashlib.sha256(dump).hexdigest() != manifest["database_sha256"]:
        raise Rejected("database_digest_mismatch")
    with psycopg.connect(target) as db:
        phase, loaded, epoch, previous = _one(
            db.execute("SELECT phase,pair_id,epoch,incident FROM recovery_control")
        )
    if phase == "verified" and loaded == pair.id and previous == incident:
        with psycopg.connect(target) as db:
            report = _one(db.execute("SELECT report FROM recovery_control"))[0]
            if not isinstance(report, dict):
                raise Rejected("missing_recovery_report")
            return report
    if phase != "loading" or loaded not in (None, pair.id):
        raise Rejected("fresh_target_required")
    if loaded is None:
        load_database(target, pair, dump, manifest["checks"]["head"])
    with psycopg.connect(target) as db:
        refs = list(references(db))

        policies = seal["policies"]
        if not isinstance(policies, dict) or any(
            policies.get(p) != v
            for p, v in db.execute("SELECT id::text,policy_id::text FROM project")
        ):
            raise Rejected("snapshot_policy_mismatch")
        if (
            [obj.manifest_fields() for obj in refs] != manifest["objects"]
            or watermark(db) != manifest["checks"]
            or restrictions(db) != seal["restrictions"]
        ):
            raise Rejected("snapshot_inventory_mismatch")
        if db.execute("""SELECT FROM budget_account a WHERE (a.spent,a.held,a.unknown_held) <>
            (SELECT coalesce(sum(spent_delta),0),coalesce(sum(held_delta),0),coalesce(sum(unknown_delta),0)
             FROM budget_ledger l WHERE (l.project_id,l.account_id)=(a.project_id,a.id)) LIMIT 1""").fetchone():
            raise Rejected("ledger_balance_mismatch")
    mappings = restore_objects(pair, objects, refs)
    verify_object_access(objects, material_reader, refs, mappings)
    with psycopg.connect(target) as db:
        _one(db.execute("SELECT FROM global_gate WHERE state='stopped' FOR UPDATE"))
        _one(
            db.execute(
                """SELECT FROM recovery_control WHERE phase='loading' AND pair_id=%s AND epoch=%s FOR UPDATE""",
                (pair.id, epoch),
            )
        )
        restore_control_identities(db, seal["identities"], str(seal["at"]))
        import_controls(db, seal["controls"], events=True, denials=history.entries)
        for entry in history.entries[count:]:
            reapply(db, entry)
        import_controls(db, seal["controls"], events=False)
        project_generations = seal["project_generations"]
        if not isinstance(project_generations, dict):
            raise Rejected("incident_mismatch")
        with db.cursor() as cursor:
            cursor.executemany(
                "UPDATE project SET generation=greatest(generation,%s) WHERE id=%s",
                [(value, project) for project, value in project_generations.items()],
            )
        reconcile_inventory(db, history)
        with db.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO restored_object VALUES (%s,%s,%s) ON CONFLICT(project_id,id)
                DO UPDATE SET physical_version=excluded.physical_version""",
                mappings,
            )
        # Invalidate restored bearer proofs and outstanding delivery leases. Immutable receipts,
        # evidence and UNKNOWN balances survive. Restored runtime roles are initially NOLOGIN.
        db.execute("DELETE FROM arp_token")
        db.execute("DELETE FROM arp_attempt")
        db.execute(
            "UPDATE outbox SET lease_token=NULL,leased_until=NULL WHERE lease_token IS NOT NULL"
        )
        generation = int(str(seal["generation"])) + 1
        db.execute("UPDATE global_gate SET state='stopped',generation=%s", (generation,))
        rebuild(db, epoch)
        new_keys = ledger.activate_target(incident, epoch, history.tip)
        for purpose, secret in asdict(new_keys).items():
            fingerprint = hashlib.sha256(secret.encode()).hexdigest()
            db.execute(
                sql.SQL("ALTER DATABASE {} SET {} TO {}").format(
                    sql.Identifier(db.info.dbname),
                    sql.Identifier("eureka", "key_" + purpose),
                    sql.Literal(fingerprint),
                )
            )
        (at,) = _one(db.execute("SELECT clock_timestamp()"))
        cut = datetime.fromisoformat(str(seal["at"]))
        report = dict(
            incident_at=cut.isoformat(),
            pair=str(pair.id),
            incident=str(incident),
            generation=generation,
            snapshot=manifest["checks"],
            lsn=manifest["lsn"],
            objects=len(mappings),
            verified_objects=[
                dict(
                    bucket=o.bucket,
                    key=o.key,
                    visibility=o.visibility,
                    length=o.length,
                    sha256=o.sha256,
                    source_version=o.version,
                    logical_version=o.logical,
                    restored_version=physical,
                )
                for o, (_, _, physical) in zip(refs, mappings, strict=True)
            ],
            denials=len(history.entries) - count,
            verified_at=at.isoformat(),
            rpo_seconds=(cut - datetime.fromisoformat(manifest["at"])).total_seconds(),
            verification_seconds=(at - cut).total_seconds(),
            residual_unknown=manifest["checks"]["unknown_held"],
        )
        db.execute(
            """UPDATE recovery_control SET phase='verified',incident=%s,verified_at=%s,report=%s""",
            (incident, at, Jsonb(report)),
        )
        return report
