"""Private paired-backup entrance for dedicated PostgreSQL databases and versioned S3."""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import boto3
import psycopg
from alembic import command
from alembic.config import Config
from botocore import UNSIGNED
from botocore.config import Config as ClientConfig
from botocore.exceptions import ClientError
from cryptography.fernet import Fernet
from psycopg import Connection, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from sqlalchemy import URL

from eureka.dare.domain.authority import Rejected
from eureka.dare.materials import verify
from eureka.dare.postgres import _bytes, _one
from eureka.deny_ledger import IndependentLedger, reconcile_inventory
from eureka.material_buckets import HIDDEN, MATERIALS

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


@dataclass(frozen=True)
class ObjectRef:
    project: str
    id: str
    logical: str
    version: str
    sha256: str
    length: int
    media: str
    visibility: str

    def manifest_fields(self) -> dict[str, object]:
        return {**asdict(self), "bucket": self.bucket, "key": self.key}

    @property
    def bucket(self) -> str:
        return HIDDEN if self.visibility == "hidden" else MATERIALS

    @property
    def key(self) -> str:
        return f"{self.project}/{self.id}"


def references(db: Connection) -> Iterator[ObjectRef]:
    rows = db.execute("""SELECT a.project_id::text,a.id::text,a.object_version,
        coalesce(r.physical_version,a.object_version),a.sha256,a.byte_length,a.media_type,a.visibility
        FROM artifact_version a LEFT JOIN restored_object r USING(project_id,id) ORDER BY a.project_id,a.id""")
    for row in rows:
        yield ObjectRef(*row)


def read_version(client: S3Client, obj: ObjectRef, version: str) -> bytes:
    response = client.get_object(Bucket=obj.bucket, Key=obj.key, VersionId=version)
    with closing(response["Body"]) as stream:
        if (
            response.get("VersionId"),
            response.get("ContentLength"),
            response.get("ContentType"),
        ) != (version, obj.length, obj.media):
            raise Rejected("object_metadata_mismatch")
        data = stream.read(obj.length + 1)
    verify(data, obj.sha256, obj.length)
    return data


def pg(program: str, dsn: str, *args: str, data: bytes | None = None) -> bytes:
    """Keep credentials and restored application data out of argv and diagnostics."""
    client = Path("/opt/eureka-pg")
    env = os.environ.copy()
    params = {k: str(v) for k, v in conninfo_to_dict(dsn).items() if v is not None}
    password = params.pop("password", None)
    if password is not None:
        env["PGPASSWORD"] = password
    env.update(PGCONNECT_TIMEOUT="5", PGCLIENTENCODING="UTF8")
    if client.exists():
        env["LD_LIBRARY_PATH"] = str(client / "lib")
        program = str(client / "bin" / program)
    result = subprocess.run(
        [program, "--dbname", make_conninfo(**params), *args],
        input=data,
        capture_output=True,
        timeout=300,
        env=env,
    )
    if result.returncode:
        # stderr from psql can include COPY rows and private query text.
        raise Rejected(f"{Path(program).name}_failed_{result.returncode}")
    return result.stdout


def watermark(db: Connection) -> dict[str, object]:
    row = _one(
        db.execute("""SELECT (SELECT version_num FROM alembic_version),
      (SELECT count(*) FROM domain_event),(SELECT count(*) FROM audit),
      (SELECT count(*) FROM outbox WHERE delivered_at IS NULL),
      (SELECT count(*) FROM event_inbox),(SELECT count(*) FROM lease WHERE closed_at IS NULL),
      (SELECT count(*) FROM run),(SELECT count(*) FROM task),(SELECT count(*) FROM arp_receipt),
      (SELECT coalesce(sum(unknown_held),0)::bigint FROM reservation)""")
    )
    return dict(
        zip(
            (
                "head",
                "events",
                "audit",
                "pending_outbox",
                "inbox",
                "leases",
                "runs",
                "tasks",
                "receipts",
                "unknown_held",
            ),
            row,
            strict=True,
        )
    )


class Pair:
    def __init__(self, directory: Path, id: UUID, key: bytes):
        self.id = id
        self.directory = directory / id.hex
        self.cipher = Fernet(key)

    def write(self, name: str, data: bytes) -> None:
        token = self.cipher.encrypt(self.id.bytes + name.encode() + b"\0" + data)
        with (self.directory / name).open("xb") as file:
            file.write(token)
            file.flush()
            os.fsync(file.fileno())

    def read(self, name: str) -> bytes:
        packet = self.cipher.decrypt((self.directory / name).read_bytes())
        prefix = self.id.bytes + name.encode() + b"\0"
        if not packet.startswith(prefix):
            raise Rejected("pair_mismatch")
        return packet[len(prefix) :]

    def backup(self, source: str, objects: S3Client, ledger: IndependentLedger) -> None:
        self.directory.mkdir(mode=0o700, parents=False, exist_ok=False)
        history = ledger.history()
        with psycopg.connect(source) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            if _one(
                db.execute("""SELECT g.state,r.phase,r.lineage FROM global_gate g,recovery_control r
                FOR SHARE OF g,r""")
            ) not in (
                ("stopped", "live", history.lineage),
                ("stopped", "verified", history.lineage),
            ):
                raise Rejected("backup_requires_stop")
            reconcile_inventory(db, history)
            snapshot, lsn, at = _one(
                db.execute("SELECT pg_export_snapshot(),pg_current_wal_lsn(),clock_timestamp()")
            )
            refs = list(references(db))
            checks = watermark(db)
            dump = pg(
                "pg_dump",
                source,
                "--data-only",
                "--no-owner",
                "--no-privileges",
                "--schema=public",
                "--snapshot",
                snapshot,
            )
        self.write("database", dump)
        for obj in refs:
            self.write(f"{obj.project}-{obj.id}", read_version(objects, obj, obj.version))
        self.write(
            "manifest",
            _bytes(
                dict(
                    pair=self.id,
                    lineage=history.lineage,
                    tip=history.tip,
                    entries=len(history.entries),
                    at=at.isoformat(),
                    lsn=lsn,
                    checks=checks,
                    database_sha256=hashlib.sha256(dump).hexdigest(),
                    objects=[o.manifest_fields() for o in refs],
                )
            ),
        )


def new_target(admin: str, config: Config) -> str:
    """Allocate an empty database with its own runtime roles. Never load into an existing project."""
    name = "eureka_restore_" + uuid4().hex
    with psycopg.connect(admin, autocommit=True) as db:
        db.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0 ALLOW_CONNECTIONS false").format(
                sql.Identifier(name)
            )
        )
        db.execute(
            sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name))
        )
        db.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(sql.Identifier(name)))
    dsn = make_conninfo(admin, dbname=name)
    params = {k: str(v) for k, v in conninfo_to_dict(dsn).items() if v is not None}
    config.attributes["recovery_url"] = URL.create(
        "postgresql+psycopg",
        username=params.get("user"),
        password=params.get("password"),
        host=params.get("host"),
        port=int(params.get("port", "5432")),
        database=name,
    )
    command.upgrade(config, "head")
    with psycopg.connect(dsn) as db:
        db.execute("UPDATE global_gate SET state='stopped'")
        db.execute("UPDATE recovery_control SET phase='loading'")
    return dsn


def load_database(dsn: str, pair: Pair, data: bytes, expected_head: str) -> None:
    with psycopg.connect(dsn) as db:
        if not db.info.dbname.startswith("eureka_restore_"):
            raise Rejected("fresh_target_required")
        if _one(db.execute("SELECT version_num FROM alembic_version")) != (expected_head,):
            raise Rejected("migration_head_mismatch")
        (epoch,) = _one(
            db.execute("""SELECT epoch FROM recovery_control WHERE phase='loading'
              AND pair_id IS NULL AND NOT EXISTS(SELECT FROM project)""")
        )
    # Use the target's migrated schema: role names and RLS policies depend on its OID/name.
    # PostgreSQL installs and validates every FK on the loaded data before the single commit.
    pre, post = (
        pg("pg_dump", dsn, "--schema-only", "--schema=public", "--no-owner", f"--section={section}")
        for section in ("pre-data", "post-data")
    )
    guard = (
        sql.SQL("""LOCK TABLE global_gate,recovery_control IN ACCESS EXCLUSIVE MODE;
        DO $$BEGIN IF NOT EXISTS(SELECT FROM recovery_control WHERE phase='loading' AND epoch={}
          AND pair_id IS NULL) OR EXISTS(SELECT FROM project) THEN RAISE EXCEPTION 'used target'; END IF; END$$;
        DROP SCHEMA public CASCADE;
        """)
        .format(sql.Literal(epoch))
        .as_string()
        .encode()
    )
    close = (
        sql.SQL("""SET LOCAL search_path=pg_catalog,public;
        CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;
        ALTER SCHEMA public OWNER TO pg_database_owner;
        UPDATE recovery_control SET phase='loading',pair_id={},epoch={},incident=NULL,verified_at=NULL;
        DO $$ BEGIN IF (SELECT state FROM global_gate)<>'stopped' THEN RAISE EXCEPTION 'invalid snapshot gate'; END IF; END $$;
        """)
        .format(sql.Literal(pair.id), sql.Literal(epoch))
        .as_string()
        .encode()
    )
    pg(
        "psql",
        dsn,
        "-X",
        "-q",
        "-1",
        "-v",
        "ON_ERROR_STOP=1",
        "-f",
        "-",
        data=b"\n".join((guard, pre, data, post, close)),
    )


def restore_objects(
    pair: Pair, client: S3Client, refs: list[ObjectRef]
) -> list[tuple[str, str, str]]:
    restored = []
    for obj in refs:
        data = pair.read(f"{obj.project}-{obj.id}")
        verify(data, obj.sha256, obj.length)
        try:
            response = client.put_object(
                Bucket=obj.bucket,
                Key=obj.key,
                Body=data,
                ContentType=obj.media,
                Metadata={"recovery-pair": str(pair.id)},
                IfNoneMatch="*",
            )
            version = response.get("VersionId")
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
            stored = client.head_object(Bucket=obj.bucket, Key=obj.key)
            if stored.get("Metadata", {}).get("recovery-pair") != str(pair.id):
                raise Rejected("target_object_conflict") from error
            version = stored.get("VersionId")
        if not version or version == "null":
            raise Rejected("versioned_storage_required")
        read_version(client, obj, version)
        restored.append((obj.project, obj.id, version))
    return restored


def _must_deny_object(reader: S3Client, obj: ObjectRef, version: str) -> None:
    try:
        reader.head_object(Bucket=obj.bucket, Key=obj.key, VersionId=version)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] == 403:
            return
        raise
    raise Rejected("object_access_exposed")


def verify_object_access(
    admin: S3Client,
    material_reader: S3Client,
    refs: list[ObjectRef],
    mappings: list[tuple[str, str, str]],
) -> None:
    if material_reader.meta.endpoint_url != admin.meta.endpoint_url:
        raise Rejected("object_endpoint_mismatch")
    with closing(
        boto3.client(
            "s3",
            endpoint_url=admin.meta.endpoint_url,
            region_name=admin.meta.region_name,
            config=ClientConfig(signature_version=UNSIGNED),
        )
    ) as anonymous:
        for obj, (_, _, physical) in zip(refs, mappings, strict=True):
            _must_deny_object(anonymous, obj, physical)
            if obj.visibility == "hidden":
                _must_deny_object(material_reader, obj, physical)
            else:
                read_version(material_reader, obj, physical)
