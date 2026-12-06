"""Independent PostgreSQL denial journal. Provision once with a separate storage identity."""

import hashlib
import json
import secrets
from dataclasses import asdict, dataclass, field
from uuid import UUID, uuid4

import psycopg
from cryptography.fernet import Fernet
from psycopg import Connection, sql

from eureka.dare.domain.authority import Denial, DenyFact, Rejected, VerifiedReceipt
from eureka.dare.postgres import _bytes, _digest, _one


@dataclass(frozen=True)
class RuntimeKeys:
    arp: str = field(repr=False)
    evidence: str = field(repr=False)
    sessions: str = field(repr=False)


@dataclass(frozen=True)
class Entry:
    project: UUID
    id: UUID
    kind: Denial
    target: UUID
    version: int
    digest: str
    receipt: UUID
    record: dict[str, object]
    tip: str


@dataclass(frozen=True)
class History:
    lineage: UUID
    entries: tuple[Entry, ...]
    tip: str


def provision_ledger(db: Connection, lineage: UUID, writer: str) -> None:
    """Run on a dedicated empty ledger database as its owner. The writer only appends."""
    db.execute("""CREATE SCHEMA deny_vault;
      CREATE TABLE deny_vault.identity(lineage uuid PRIMARY KEY);
      CREATE TABLE deny_vault.entry(seq bigint PRIMARY KEY, id uuid UNIQUE NOT NULL, sealed bytea NOT NULL);
      CREATE TABLE deny_vault.incident(id uuid PRIMARY KEY,epoch uuid UNIQUE NOT NULL,sealed bytea NOT NULL);
      CREATE TABLE deny_vault.activation(incident uuid PRIMARY KEY REFERENCES deny_vault.incident, epoch uuid UNIQUE NOT NULL, sealed bytea NOT NULL);
      REVOKE ALL ON SCHEMA deny_vault FROM PUBLIC;""")
    db.execute("INSERT INTO deny_vault.identity VALUES (%s)", (lineage,))
    role = sql.Identifier(writer)
    db.execute(sql.SQL("GRANT USAGE ON SCHEMA deny_vault TO {}").format(role))
    db.execute(sql.SQL("GRANT SELECT ON deny_vault.identity TO {}").format(role))
    db.execute(
        sql.SQL(
            "GRANT SELECT,INSERT ON deny_vault.entry,deny_vault.incident,deny_vault.activation TO {}"
        ).format(role)
    )


def inventory(db: Connection) -> dict[UUID, tuple[str, UUID | None]]:
    rows = db.execute("""SELECT d.id,d.fact_sha256,c.receipt_ref FROM deny_pending d
        LEFT JOIN deny_confirmation c ON c.deny_id=d.id UNION ALL
        SELECT w.id,w.sha256,c.receipt FROM publication_withdrawal w
        LEFT JOIN publication_confirmation c USING(project_id,id) UNION ALL SELECT id,sha,receipt FROM absent_denial""").fetchall()
    result = {key: (sha, receipt) for key, sha, receipt in rows}
    if len(result) != len(rows):
        raise Rejected("deny_id_collision")
    return result


def reconcile_inventory(db: Connection, history: History) -> None:
    if inventory(db) != {e.id: (e.digest, e.receipt) for e in history.entries}:
        raise Rejected("deny_inventory_mismatch")


class IndependentLedger:
    def __init__(self, source: str, vault: str, lineage: UUID, key: bytes) -> None:
        self.source = source
        self.vault = vault
        self.lineage = lineage
        self._cipher = Fernet(key)

    def _read(self, db: Connection) -> History:
        if db.execute("SELECT lineage FROM deny_vault.identity").fetchall() != [(self.lineage,)]:
            raise Rejected("ledger_identity_mismatch")
        previous = str(self.lineage)
        entries: list[Entry] = []
        for seq, key, sealed in db.execute(
            "SELECT seq,id,sealed FROM deny_vault.entry ORDER BY seq"
        ):
            packet = json.loads(self._cipher.decrypt(bytes(sealed)))
            if (packet["previous"], packet["seq"], packet["id"]) != (
                previous,
                len(entries) + 1,
                str(key),
            ) or seq != len(entries) + 1:
                raise Rejected("ledger_chain_mismatch")
            previous = hashlib.sha256(sealed).hexdigest()
            entries.append(
                Entry(
                    UUID(packet["project"]),
                    key,
                    Denial(packet["kind"]),
                    UUID(packet["target"]),
                    packet["version"],
                    packet["sha256"],
                    UUID(packet["receipt"]),
                    packet["record"],
                    previous,
                )
            )
        return History(self.lineage, tuple(entries), previous)

    def history(self) -> History:
        with psycopg.connect(self.vault, connect_timeout=5) as db:
            return self._read(db)

    def checkpoint(self) -> tuple[UUID, str]:
        history = self.history()
        records = ",".join(
            f"{e.id}:{e.digest}:{e.receipt}" for e in sorted(history.entries, key=lambda e: e.id)
        )
        return history.lineage, hashlib.sha256(records.encode()).hexdigest()

    def append_and_verify(self, fact: DenyFact) -> VerifiedReceipt:
        if (
            _digest(
                [
                    fact.id,
                    fact.project,
                    fact.kind,
                    fact.target,
                    fact.version,
                    fact.recorded_at,
                    fact.request_sha256,
                ]
            )
            != fact.sha256
        ):
            raise Rejected("deny_digest_mismatch")
        publication = fact.kind == Denial.WITHDRAW_PUBLICATION
        table = "publication_withdrawal" if publication else "deny_pending"
        with psycopg.connect(self.source, connect_timeout=5) as source:
            source.execute("SELECT set_config('eureka.project_id',%s,true)", (str(fact.project),))
            if _one(source.execute("SELECT lineage FROM recovery_control"))[0] != self.lineage:
                raise Rejected("ledger_identity_mismatch")
            (record,) = _one(
                source.execute(
                    sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE project_id=%s AND id=%s").format(
                        sql.Identifier(table)
                    ),
                    (fact.project, fact.id),
                )
            )
            if publication:
                (review,) = _one(
                    source.execute(
                        """SELECT to_jsonb(r) FROM publication_review r
                    WHERE project_id=%s AND id=%s""",
                        (fact.project, fact.target),
                    )
                )
                record["withdrawn_review"] = review
            if record["sha256" if publication else "fact_sha256"] != fact.sha256:
                raise Rejected("deny_receipt_mismatch")
        with psycopg.connect(self.vault, connect_timeout=5) as db:
            db.execute("SET LOCAL lock_timeout='5s'")
            db.execute("SELECT pg_advisory_xact_lock(207027)")
            history = self._read(db)
            prior = next((e for e in history.entries if e.id == fact.id), None)
            if prior:
                if prior.digest != fact.sha256 or prior.record != record:
                    raise Rejected("deny_receipt_mismatch")
                receipt = prior.receipt
            else:
                receipt = uuid4()
                seq = len(history.entries) + 1
                sealed = self._cipher.encrypt(
                    _bytes(
                        dict(
                            **asdict(fact),
                            receipt=receipt,
                            seq=seq,
                            previous=history.tip,
                            record=record,
                        )
                    )
                )
                db.execute("INSERT INTO deny_vault.entry VALUES (%s,%s,%s)", (seq, fact.id, sealed))
        # Verify the durable record on another connection after COMMIT.
        verified = next(e for e in self.history().entries if e.id == fact.id)
        if (verified.digest, verified.receipt) != (fact.sha256, receipt):
            raise Rejected("deny_receipt_mismatch")
        return VerifiedReceipt(fact.id, fact.sha256, receipt)

    def seal_incident(self, incident: UUID, epoch: UUID, packet: dict[str, object]) -> None:
        sealed = self._cipher.encrypt(_bytes(packet))
        with psycopg.connect(self.vault, connect_timeout=5) as db:
            db.execute(
                "INSERT INTO deny_vault.incident VALUES (%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                (incident, epoch, sealed),
            )
            if self.incident_packet(db, incident) != json.loads(_bytes(packet)):
                raise Rejected("incident_mismatch")

    def incident_packet(self, db: Connection, incident: UUID) -> dict[str, object]:
        (sealed,) = _one(
            db.execute("SELECT sealed FROM deny_vault.incident WHERE id=%s", (incident,))
        )
        packet = json.loads(self._cipher.decrypt(bytes(sealed)))
        if (
            not isinstance(packet, dict)
            or packet.get("incident") != str(incident)
            or packet.get("lineage") != str(self.lineage)
        ):
            raise Rejected("incident_mismatch")
        return packet

    def runtime_keys(self, incident: UUID, epoch: UUID) -> RuntimeKeys:
        """Private deployment host only. Never include key material in a recovery report."""
        with psycopg.connect(self.vault, connect_timeout=5) as db:
            (sealed,) = _one(
                db.execute(
                    "SELECT sealed FROM deny_vault.activation WHERE incident=%s AND epoch=%s",
                    (incident, epoch),
                )
            )
        packet = json.loads(self._cipher.decrypt(bytes(sealed)))
        if (packet["incident"], packet["epoch"], packet["lineage"]) != (
            str(incident),
            str(epoch),
            str(self.lineage),
        ):
            raise Rejected("activation_mismatch")
        return RuntimeKeys(**packet["keys"])

    def activate_target(self, incident: UUID, epoch: UUID, tip: str) -> RuntimeKeys:
        with psycopg.connect(self.vault, connect_timeout=5) as db:
            db.execute("SELECT pg_advisory_xact_lock(207027)")
            packet = self.incident_packet(db, incident)
            if packet["tip"] != tip or self._read(db).tip != tip:
                raise Rejected("incident_mismatch")
            keys = RuntimeKeys(*(secrets.token_hex(32) for _ in range(3)))
            sealed = self._cipher.encrypt(
                _bytes(
                    dict(incident=incident, epoch=epoch, lineage=self.lineage, keys=asdict(keys))
                )
            )
            db.execute(
                "INSERT INTO deny_vault.activation VALUES (%s,%s,%s) ON CONFLICT (incident) DO NOTHING",
                (incident, epoch, sealed),
            )
            if _one(
                db.execute("SELECT epoch FROM deny_vault.activation WHERE incident=%s", (incident,))
            ) != (epoch,):
                raise Rejected("incident_already_used")
        return self.runtime_keys(incident, epoch)
