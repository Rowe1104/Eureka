"""Normal private composition root for ARP, its isolated upload origin and Essence."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from typing import Literal
from urllib.request import urlopen
from uuid import UUID, uuid4

import psycopg
import uvicorn
import yaml  # type: ignore[import-untyped]
from alembic.config import Config
from alembic.script import ScriptDirectory
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import InvalidToken
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from eureka.api import health
from eureka.arp_evidence import OfflineEvidence, StaffCredential
from eureka.arp_offline import create_offline_apps
from eureka.dare.arp import OfflineARP
from eureka.dare.arp_access import Enrollment, digest
from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import PostgresAuthority, _one
from eureka.dare.research_views import operations
from eureka.deny_ledger import IndependentLedger, inventory
from eureka.governance import Governance
from eureka.material_buckets import MATERIALS, QUARANTINE
from eureka.private_config import (
    CA,
    CONTRACT,
    DESTINATION,
    MATERIAL_POLICY,
    SOURCE,
    SOURCE_SHA,
    STAFF_SCOPES,
    STATE,
    Connections,
    PrivateConfig,
    objects,
)
from eureka.research_reads import ResearchReads
from eureka.web_workspace import BrowserIdentity, create_workspace

LOG = logging.getLogger("eureka.private")
DEPENDENCY_ERRORS = (Rejected, psycopg.Error, OSError, ClientError, BotoCoreError, InvalidToken)


def port(name: str) -> int:
    result = int(environ[name])
    if not 1 <= result <= 65535:
        raise ValueError("Invalid loopback port")
    return result


class PreviewBuild(BaseModel):
    """Non-secret facts written by the local deployer after inspecting both built images."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    pr: int = Field(gt=0)
    work_package: str = Field(pattern=r"^WP-[0-9]{2}$")
    data_type: Literal["synthetic"]
    source_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    tested_candidate_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    runtime_image: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    web_image: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    freshness: Literal["current", "stale"]
    updated_at: datetime


@dataclass(frozen=True)
class Deployment:
    config: PrivateConfig
    connections: Connections
    store: MaterialStore
    ledger: IndependentLedger
    heads: frozenset[str]

    @classmethod
    def load(cls) -> Deployment:
        config = PrivateConfig.load()
        connections = Connections.runtime(config)
        return cls(
            config,
            connections,
            MaterialStore(objects(), QUARANTINE, MATERIALS),
            IndependentLedger(
                connections.pg,
                connections.vault,
                config.lineage,
                config.vault_key.get_secret_value().encode(),
            ),
            frozenset(ScriptDirectory.from_config(Config("/app/alembic.ini")).get_heads()),
        )

    def database_binding(self) -> tuple[UUID, str]:
        c = self.config
        project = c.ref("project")
        with psycopg.connect(self.connections.pg) as db:
            if (
                frozenset(row[0] for row in db.execute("SELECT version_num FROM alembic_version"))
                != self.heads
            ):
                raise Rejected("migration_head_mismatch")
            lineage, phase = _one(db.execute("SELECT lineage,phase FROM recovery_control"))
            if lineage != c.lineage or phase != "live":
                raise Rejected("private_recovery_locked")
            for purpose, secret in (("arp", c.arp_key), ("evidence", c.evidence_key)):
                if (
                    _one(db.execute("SELECT current_setting(%s,true)", ("eureka.key_" + purpose,)))[
                        0
                    ]
                    != hashlib.sha256(secret.get_secret_value().encode()).hexdigest()
                ):
                    raise Rejected("private_key_binding_mismatch")
            db.execute("""SELECT set_config('role','eureka_kernel_' || oid,true)
                          FROM pg_database WHERE datname=current_database()""")
            db.execute("SELECT set_config('eureka.project_id',%s,true)", (str(project),))
            row = db.execute(
                """SELECT p.policy_id,a.object_version FROM project p
                JOIN artifact_version a ON a.project_id=p.id AND a.id=%s
                JOIN research_goal g ON g.project_id=p.id AND g.id=%s WHERE p.id=%s
                AND (a.sha256,a.byte_length,a.media_type)=(%s,%s,'application/json')""",
                (c.ref("source"), c.ref("goal"), project, SOURCE_SHA, len(SOURCE)),
            ).fetchone()
            if row is None:
                raise Rejected("private_project_uninitialized")
            # Enrollment is bound to its initial policy and cannot silently widen after rotation.
            policy = db.execute(
                "SELECT id FROM policy_version WHERE project_id=%s AND version=1", (project,)
            ).fetchone()
            if policy is None:
                raise Rejected("private_policy_missing")
            return policy[0], row[1]

    def check(self) -> None:
        policy, version = self.database_binding()
        self.store.read(
            self.config.ref("project"),
            MaterialObject(
                self.config.ref("source"),
                version,
                SOURCE_SHA,
                len(SOURCE),
                "application/json",
                policy,
            ),
        )
        self.check_denials()

    def deny_inventory(self) -> dict[UUID, tuple[str, UUID | None]]:
        with psycopg.connect(self.connections.pg) as db:
            db.execute(
                "SELECT set_config('eureka.project_id',%s,true)", (str(self.config.ref("project")),)
            )
            return inventory(db)

    def check_denials(self) -> None:
        for _ in range(3):
            before = self.deny_inventory()
            history = self.ledger.history()
            if before == self.deny_inventory():
                break
        else:
            raise Rejected("private_denial_snapshot_busy")
        journal = {entry.id: (entry.digest, entry.receipt) for entry in history.entries}
        if journal.keys() - before.keys() or any(
            (receipt is not None and journal.get(key) != (sha, receipt))
            or (key in journal and journal[key][0] != sha)
            for key, (sha, receipt) in before.items()
        ):
            raise Rejected("deny_inventory_mismatch")
        # A pending fact can be confirmed by retrying the original DARE command.

    def status(self) -> dict[str, object]:
        """Operator-only snapshot, invoked through the local container CLI."""
        c = self.config
        ctx = c.context("staff")
        with psycopg.connect(self.connections.pg) as db:
            recovery = db.execute(
                "SELECT failures,last_error,retry_at FROM recovery_binding WHERE project_id=%s",
                (ctx.project,),
            ).fetchone()
            decision = db.execute(
                "SELECT failures,last_error,retry_at FROM decision_scan_progress WHERE project_id=%s",
                (ctx.project,),
            ).fetchone()
        authority = PostgresAuthority(self.connections.pg)
        with authority._authorized(ctx, Scope.OPERATIONS_READ, allow_paused=True) as (
            db,
            project,
            _,
        ):
            data = operations(db, ctx.project)
            last_event = _one(
                db.execute(
                    "SELECT max(occurred_at) FROM domain_event WHERE project_id=%s", (ctx.project,)
                )
            )[0]
        return dict(
            project=str(ctx.project),
            state=project.state,
            recovery=recovery,
            decision=decision,
            last_event=last_event,
            **data,
        )


def create_private_apps(
    deployment: Deployment, origin: str, objects_origin: str
) -> dict[str, FastAPI]:
    c = deployment.config
    policy, _ = deployment.database_binding()
    project = c.ref("project")
    limits = dict(
        max_tasks=1,
        max_concurrent_tasks=1,
        max_runtime_seconds=60,
        max_actions=6,
        max_upload_bytes=1024,
        resource_caps=[
            {"unit_ref": "actions", "maximum": 6},
            {"unit_ref": "seconds", "maximum": 50},
        ],
    )
    member = Enrollment(
        c.context("owner"),
        digest(c.owner_token.get_secret_value()),
        c.ref("agent"),
        policy,
        limits,
        ("counter",),
        MATERIAL_POLICY,
        DESTINATION,
        c.ref("counter/attestation"),
        {"input": "fixed", "grader": "synthetic-client"},
        ("observe",),
    )
    arp = OfflineARP(
        deployment.connections.pg,
        member,
        deployment.store,
        deployment.ledger,
        c.arp_key.get_secret_value(),
        frozenset({"fixture"}),
    )
    staff_token = c.staff_token.get_secret_value()
    staff = (
        StaffCredential(
            c.context("staff"), digest(staff_token), frozenset(STAFF_SCOPES), c.expires
        ),
    )
    args = (deployment.connections.pg, project, c.evidence_key.get_secret_value(), staff)
    evidence = OfflineEvidence(*args, member=member)
    governance = Governance(*args)
    identities: tuple[BrowserIdentity, ...] = (
        BrowserIdentity("Private operator", digest(c.browser_code.get_secret_value()), staff_token),
    )
    studio_staff: tuple[StaffCredential, ...] = staff
    if c.resource_admin is not None:
        token = c.resource_admin.token.get_secret_value()
        studio_staff += (
            StaffCredential(
                c.context("manager"),
                digest(token),
                frozenset({Scope.READ, Scope.OPERATIONS_READ, Scope.ADMIN}),
                c.expires,
            ),
        )
        identities += (
            BrowserIdentity(
                "Resource administrator",
                digest(c.resource_admin.browser_code.get_secret_value()),
                token,
            ),
        )
    reads = ResearchReads(*args, member=member)
    studio_reads = ResearchReads(*args[:3], studio_staff, member=member)
    api, storage = create_offline_apps(
        arp, CONTRACT, origin, objects_origin, evidence=evidence, reads=reads, governance=governance
    )
    status_reader: Callable[[], dict[str, object]] | None = None
    if environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
        build_file = Path("/run/eureka-preview/build.json")
        protocol_version = str(yaml.safe_load(CONTRACT.read_bytes())["info"]["version"])

        def preview_status() -> dict[str, object]:
            build = PreviewBuild.model_validate_json(build_file.read_bytes())
            deployment.check()
            return dict(
                **build.model_dump(mode="json"),
                migration=", ".join(sorted(deployment.heads)),
                protocol=f"ARP {protocol_version}",
                status="ready",
            )

        status_reader = preview_status

    workspace = create_workspace(
        studio_reads,
        arp,
        evidence,
        governance,
        identities,
        participation_url=None if status_reader else f"{origin}/participate",
        preview_status=status_reader,
    )
    for app in (api, storage, workspace):
        app.add_api_route("/healthz", health)
        app.add_api_route("/readyz", readiness(deployment))
    return {"api": api, "objects": storage, "workspace": workspace}


def readiness(deployment: Deployment) -> Callable[[], JSONResponse]:
    def ready() -> JSONResponse:
        try:
            deployment.check()
        except DEPENDENCY_ERRORS as exc:
            ref = uuid4()
            reason = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
            LOG.warning("private_not_ready reason=%s correlation_id=%s", reason, ref)
            return JSONResponse(
                {"status": "unavailable", "correlation_id": str(ref)},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse({"status": "ready"}, headers={"Cache-Control": "no-store"})

    return ready


def serve(service: str) -> None:
    arp_port, object_port = port("ARP_PORT"), port("ARP_OBJECTS_PORT")
    if arp_port == object_port:
        raise ValueError("The ARP and object ports must differ")
    deployment = Deployment.load()
    deployment.check()
    if deployment.config.expires <= datetime.now(UTC):
        raise Rejected("private_bootstrap_grants_expired")
    apps = create_private_apps(
        deployment, f"https://127.0.0.1:{arp_port}", f"https://127.0.0.1:{object_port}"
    )
    uvicorn.run(
        apps[service],
        host="0.0.0.0",
        port=8443,
        ssl_certfile=str(CA),
        ssl_keyfile=str(STATE / "tls.key"),
        proxy_headers=False,
        access_log=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "api",
            "objects",
            "workspace",
            "probe",
            "status",
            "browser-code",
            "resource-admin-code",
            "owner-token",
            "ca",
        ),
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        if args.action in ("api", "objects", "workspace"):
            serve(args.action)
        elif args.action == "probe":
            with urlopen(
                "https://127.0.0.1:8443/readyz",
                timeout=8,
                context=ssl.create_default_context(cafile=str(CA)),
            ) as response:
                if json.load(response) != {"status": "ready"}:
                    raise Rejected("private_probe_failed")
        elif args.action == "status":
            print(json.dumps(Deployment.load().status(), default=str))
        elif args.action == "ca":
            print(CA.read_text(), end="")
        elif args.action == "resource-admin-code":
            admin = PrivateConfig.load().resource_admin
            if admin is None:
                raise Rejected("resource_admin_not_configured")
            print(admin.browser_code.get_secret_value())
        else:
            c = PrivateConfig.load()
            print(
                (
                    c.browser_code if args.action == "browser-code" else c.owner_token
                ).get_secret_value()
            )
    except (*DEPENDENCY_ERRORS, ValueError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
        raise SystemExit(f"private_runtime_failed reason={reason}") from None


if __name__ == "__main__":
    main()
