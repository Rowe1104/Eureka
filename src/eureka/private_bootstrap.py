"""Explicit, one-time bootstrap of the versioned local counter project."""

import argparse
import hashlib
import json
import re
import secrets
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from os import environ, replace
from pathlib import Path
from uuid import UUID

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from psycopg import Connection, sql
from psycopg.types.json import Jsonb

from eureka.agenda_counter import PLANNER, TOTAL_RESOURCES
from eureka.dare.counter_contracts import CounterEnvironment
from eureka.dare.domain.authority import Consent, Manifest, Rejected, Scope
from eureka.dare.domain.research import Coverage, Goal
from eureka.dare.postgres import _digest, _one
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.practice_contracts import PRACTICE
from eureka.deny_ledger import provision_ledger
from eureka.material_buckets import MATERIALS
from eureka.private_config import (
    API_ROLE,
    CA,
    CAPS,
    DESTINATION,
    MATERIAL_POLICY,
    SOURCE,
    SOURCE_SHA,
    STAFF_SCOPES,
    STATE,
    SUBJECT,
    VAULT_ROLE,
    WINDOW,
    Connections,
    PrivateConfig,
    database,
    objects,
)
from eureka.private_study_setup import CONFIGURATION_ATTEMPTS, StudyInput
from eureka.private_study_setup import install as install_study
from eureka.research_sdk import visibility
from eureka.research_sdk.private_method import CONFIGURATION_LAB, CONFIGURATION_RELEASE

RULES = {
    "required_capabilities": ["observe"],
    "allowed_tools": ["counter"],
    "keep_conditions": ["input"],
    "independent_conditions": ["grader"],
    "required_data_scope": "public_inputs",
    "delivery": "observation@1",
    "verification": "validate@1",
    "outcome_rules": "branch@1",
    "stop_rule": "one_sample@1",
    "cost_basis": "measurement@1",
}


def write_private(path: Path, data: bytes, *, public: bool = False) -> None:
    from os import O_CREAT, O_EXCL, O_WRONLY, fdopen, fsync
    from os import open as open_fd

    temporary = path.with_name(path.name + "." + secrets.token_hex(8))
    try:
        with fdopen(
            open_fd(temporary, O_WRONLY | O_CREAT | O_EXCL, 0o644 if public else 0o600), "wb"
        ) as dest:
            dest.write(data)
            dest.flush()
            fsync(dest.fileno())
        replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def prepare(lineage: UUID, initialized: bool) -> PrivateConfig:
    manifest = STATE / "private.json"
    if not manifest.exists():
        if initialized:
            raise Rejected("private_config_missing_for_existing_project")
        now = datetime.now(UTC)
        values = {
            name: secrets.token_urlsafe(48)
            for name in (
                "api_password",
                "vault_password",
                "arp_key",
                "evidence_key",
                "owner_token",
                "staff_token",
                "browser_code",
            )
        }
        write_private(
            manifest,
            json.dumps(
                {
                    **values,
                    "version": 1,
                    "lineage": str(lineage),
                    "created": now.isoformat(),
                    "expires": (now + timedelta(days=30)).isoformat(),
                    "vault_key": Fernet.generate_key().decode(),
                }
            ).encode(),
        )
    config = PrivateConfig.load()
    if config.lineage != lineage:
        raise Rejected("private_config_lineage_mismatch")
    certificate, private_key = CA, STATE / "tls.key"
    if not (certificate.is_file() and private_key.is_file()):
        if initialized:
            raise Rejected("private_tls_missing_for_existing_project")
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Eureka private loopback")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(UTC) - timedelta(minutes=2))
            .not_valid_after(datetime.now(UTC) + timedelta(days=365))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.IPAddress(IPv4Address("127.0.0.1")),
                        x509.DNSName("private-workspace"),
                    ]
                ),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        certificate.unlink(missing_ok=True)
        write_private(
            private_key,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        write_private(certificate, cert.public_bytes(serialization.Encoding.PEM), public=True)
    return config


def login(db: Connection, name: str, password: str) -> None:
    verifier = db.pgconn.encrypt_password(password.encode(), name.encode(), b"scram-sha-256")
    db.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOINHERIT NOBYPASSRLS PASSWORD {}").format(
            sql.Identifier(name),
            sql.Literal(verifier.decode()),
        )
    )


def vault(config: PrivateConfig, initialized: bool) -> None:
    conninfo = database("vault_provisioner", environ["TEST_VAULT_PASSWORD"], vault=True)
    with psycopg.connect(conninfo) as db:
        if _one(db.execute("SELECT to_regclass('deny_vault.identity')"))[0] is None:
            if initialized:
                raise Rejected("private_ledger_missing_for_existing_project")
            login(db, VAULT_ROLE, config.vault_password.get_secret_value())
            provision_ledger(db, config.lineage, VAULT_ROLE)
        elif db.execute("SELECT lineage FROM deny_vault.identity").fetchall() != [
            (config.lineage,)
        ]:
            raise Rejected("ledger_identity_mismatch")
    with psycopg.connect(Connections.runtime(config).vault) as db:
        if db.execute("SELECT lineage FROM deny_vault.identity").fetchall() != [(config.lineage,)]:
            raise Rejected("ledger_identity_mismatch")


class BootstrapCommands(PostgresResearch):
    """Run existing DARE commands in savepoints of the atomic install transaction."""

    def __init__(self, db: Connection) -> None:
        super().__init__("")
        self.db = db

    @contextmanager
    def _transaction(self, project: UUID, actor: UUID | None) -> Iterator[Connection]:
        with self.db.transaction():
            self.db.execute("""SELECT set_config('role','eureka_kernel_' || oid,true)
                FROM pg_database WHERE datname=current_database()""")
            self.db.execute(
                "SELECT set_config('eureka.project_id',%s,true),set_config('eureka.actor_id',%s,true)",
                (str(project), str(actor or "")),
            )
            yield self.db
            self.db.execute("RESET ROLE")


def source_version(config: PrivateConfig, name: str = "source", data: bytes = SOURCE) -> str:
    key = f"{config.ref('project')}/{config.ref(name)}"
    with closing(objects()) as s3:
        try:
            s3.put_object(
                Bucket=MATERIALS,
                Key=key,
                Body=data,
                ContentType="application/json",
                IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        item = s3.get_object(Bucket=MATERIALS, Key=key)
        with closing(item["Body"]) as body:
            if body.read(len(data) + 1) != data or item["ContentType"] != "application/json":
                raise Rejected("private_source_mismatch")
        version = item.get("VersionId")
        if not version or version == "null":
            raise Rejected("private_source_unversioned")
        return version


def manifest_digest(
    study: StudyInput | None,
    action_limit: int,
    *,
    failure_visibility: bool = False,
    method_trial: bool = False,
    mechanism: bool = False,
    agenda_goal: str | None = None,
    agenda_rounds: int = 1,
    counter_environment: CounterEnvironment | None = None,
) -> str:
    if mechanism and study is not None:
        inputs: list[object] = ["counter-intervention@1", study.model_dump(), action_limit, RULES]
        if agenda_goal:
            inputs.extend([PLANNER, agenda_goal, TOTAL_RESOURCES])
            # Preserve the original one-round manifest digest on existing installations.
            if agenda_rounds != 1:
                inputs.append({"agenda_rounds": agenda_rounds})
            if counter_environment is not None and not counter_environment.is_default:
                inputs.append({"counter_environment": counter_environment.model_dump(mode="json")})
        return _digest(inputs)
    if failure_visibility:
        return _digest([visibility.PROTOCOL, visibility.source(), action_limit, RULES])
    if study is None:
        return _digest(["private-counter", 1, RULES, CAPS])
    inputs = ["private-paired-study", 1, study.model_dump(), action_limit, RULES]
    if method_trial:
        inputs.extend((CONFIGURATION_RELEASE, CONFIGURATION_ATTEMPTS))
    return _digest(inputs)


def install_project(
    db: Connection,
    config: PrivateConfig,
    version: str,
    study: StudyInput | None,
    action_limit: int,
    failure_visibility: bool,
    method_trial: bool,
    mechanism: bool = False,
    bounded_goal: str | None = None,
    *,
    bounded_practice: bool = False,
    agenda_goal: str | None = None,
    agenda_rounds: int = 1,
    counter_environment: CounterEnvironment | None = None,
) -> UUID:
    if counter_environment is not None and not counter_environment.is_default:
        if not (mechanism and agenda_goal) or environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
            raise Rejected("invalid_counter_environment")
    manager = config.context("manager", "create project")
    project = manager.project
    db.execute(
        "INSERT INTO actor VALUES (%s,%s,'governance',true,false)",
        (manager.actor, config.ref("manager/team")),
    )
    for name, kind in (
        ("staff", "governance"),
        ("scanner", "governance"),
        ("owner", "participant"),
        ("agent", "agent"),
    ):
        db.execute(
            "INSERT INTO actor VALUES (%s,%s,%s,false,false)",
            (config.ref(name), config.ref(name + "/team"), kind),
        )
    db.execute(
        "INSERT INTO agent VALUES (%s,%s,'private-counter','1','{}',ARRAY['observe'],'offline')",
        (config.ref("agent"), config.ref("owner")),
    )
    commands = BootstrapCommands(db)
    study_scopes = (Scope.POLICY, Scope.JUDGMENT_APPEND) if study or failure_visibility else ()
    commands.create_project(
        manager,
        Manifest(
            manifest_digest(
                study,
                action_limit,
                failure_visibility=failure_visibility,
                method_trial=method_trial,
                mechanism=mechanism,
                agenda_goal=agenda_goal,
                agenda_rounds=agenda_rounds,
                counter_environment=counter_environment,
            ),
            _digest({"count": "integer"}),
            config.ref("bootstrap/approval"),
        ),
        Consent(
            manager.grant,
            manager.actor,
            1,
            (*STAFF_SCOPES, Scope.ADMIN, *study_scopes),
            config.expires,
        ),
    )
    db.execute("UPDATE actor SET may_create_project=false WHERE id=%s", (manager.actor,))
    for name, scopes in (
        ("staff", STAFF_SCOPES),
        ("scanner", (Scope.READ, Scope.ADMIN)),
        ("owner", (Scope.READ,)),
    ):
        ctx = config.context(name)
        commands.issue_grant(
            config.context("manager", f"grant {name}"),
            Consent(ctx.grant, ctx.actor, 1, scopes, config.expires),
        )
    policy = commands.current_policy(manager)
    install_counter(
        db,
        config,
        policy,
        version,
        primary_unit="action" if study or failure_visibility else "actions",
    )
    goal = Goal(
        config.ref("goal"),
        "Count observations in the synthetic counter input",
        config.ref("pack"),
        (Coverage(SUBJECT, WINDOW, config.created, config.ref("source"), SUBJECT),),
    )
    if study is not None or failure_visibility:
        goal = install_study(
            db,
            config,
            commands,
            policy,
            RULES,
            study,
            action_limit,
            source_version,
            method_trial=method_trial,
            mechanism=mechanism,
            agenda_goal=agenda_goal,
            agenda_rounds=agenda_rounds,
            counter_environment=counter_environment,
        )
    if bounded_goal is not None:
        from eureka.private_bounded_setup import install

        goal = install(db, config, policy, bounded_goal, practice=bounded_practice)
    created = commands.create_goal(config.context("manager", "create goal"), goal)
    if method_trial:
        db.execute(
            "INSERT INTO method_lab VALUES (%s,%s,'pilot',%s,%s)",
            (
                project,
                goal.id,
                config.ref("study/template/" + CONFIGURATION_LAB),
                config.ref("study/source"),
            ),
        )
    if not mechanism and bounded_goal is None:
        commands.mark_window_due(
            config.context("manager", "initial window", 1), goal.id, SUBJECT, WINDOW, created
        )
    scanner = config.context("scanner")
    db.execute(
        """INSERT INTO recovery_binding(project_id,actor_id,grant_id,consent_version,global_generation,project_generation)
                  VALUES (%s,%s,%s,%s,%s,%s)""",
        (project, scanner.actor, scanner.grant, 1, 0, 0),
    )
    return project


def install_counter(
    db: Connection, c: PrivateConfig, policy: UUID, version: str, *, primary_unit: str
) -> None:
    project, source, template, method = (
        c.ref(name) for name in ("project", "source", "template", "method")
    )
    db.execute(
        "INSERT INTO material_schema VALUES (%s,%s,'structured_observation',%s)",
        (project, policy, Jsonb({"count": "integer"})),
    )
    db.execute(
        """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,media_type,visibility,schema_id)
                  VALUES (%s,%s,%s,%s,%s,'application/json','public',%s)""",
        (project, source, version, SOURCE_SHA, len(SOURCE), policy),
    )
    pack = dict(
        kind="observation_pack",
        version_ref="counter-pack@1",
        source_refs=[str(source)],
        subject_identity_rule_ref="counter@1",
        probe_ref="count@1",
        comparison_policy_ref="same_inputs@1",
        window_policy_ref="initial@1",
        budget_policy_ref="zero-fee-counter@1",
    )
    db.execute(
        "INSERT INTO research_pack VALUES (%s,%s,%s,'counter@1',%s,'observe','obs@1',60,%s,1)",
        (project, c.ref("pack"), policy, Jsonb(pack), Jsonb(CAPS)),
    )
    db.execute(
        "INSERT INTO approved_method VALUES (%s,%s,%s,'counter@1','pilot','obs@1',%s)",
        (project, method, policy, _digest(["counter@1", RULES])),
    )
    db.execute(
        """INSERT INTO research_template VALUES (%s,%s,%s,'counter@1','observe','pilot','obs@1',%s,%s,60,%s)""",
        (project, template, policy, method, Jsonb(RULES), Jsonb(CAPS)),
    )
    db.execute(
        """INSERT INTO decision_policy VALUES (%s,%s,%s,1,ARRAY['followup','challenge','followup','new_direction'],
                  %s,4,5,60,60)""",
        (project, c.ref("selection"), policy, primary_unit),
    )
    db.execute(
        """INSERT INTO decision_template VALUES (%s,%s,false,'{}',%s,ARRAY['observe'],false,%s,%s,%s,NULL)""",
        (
            project,
            template,
            Jsonb({"input": "fixed", "grader": "original"}),
            MATERIAL_POLICY,
            DESTINATION,
            policy,
        ),
    )
    rows = [("resource", project, unit, limit) for unit, limit in CAPS.items()]
    rows += [("project_slot", project, "slot", 1), ("actor_slot", c.ref("agent"), "slot", 1)]
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,starts_at,ends_at,limit_units)
                       VALUES (%s,%s,%s,%s,%s,0,%s,'-infinity',coalesce(%s::timestamptz,'infinity'),%s)""",
            [
                (
                    project,
                    c.ref(f"budget/{kind}/{unit}"),
                    kind,
                    scope,
                    unit,
                    c.ref("budget/window"),
                    c.expires if kind == "resource" else None,
                    limit,
                )
                for kind, scope, unit, limit in rows
            ],
        )


def bootstrap(
    study: StudyInput | None = None,
    action_limit: int = 2,
    *,
    failure_visibility: bool = False,
    method_trial: bool = False,
    resource_admin: bool = False,
    wp01_preview: bool = False,
    wp03_preview: bool = False,
    bounded_goal: str | None = None,
    bounded_practice: bool = False,
    agenda_goal: str | None = None,
    agenda_rounds: int | None = None,
    counter_environment: CounterEnvironment | None = None,
) -> UUID:
    if (
        counter_environment is not None
        and not counter_environment.is_default
        and (not agenda_goal or environ.get("EUREKA_PRIVATE_PREVIEW") == "1")
    ):
        raise Rejected("invalid_counter_environment")
    if agenda_rounds is not None and (
        not agenda_goal or type(agenda_rounds) is not int or agenda_rounds not in (1, 2, 3)
    ):
        raise Rejected("invalid_agenda_rounds")
    rounds = agenda_rounds or 1
    if agenda_goal is not None and (
        not 1 <= len(agenda_goal.strip()) <= 512
        or study is None
        or bounded_goal is not None
        or wp01_preview
        or wp03_preview
        or method_trial
        or failure_visibility
        or action_limit != 2
        or environ.get("EUREKA_PRIVATE_PREVIEW") == "1"
    ):
        raise Rejected("invalid_agenda_counter_goal")
    if bounded_practice and (bounded_goal is None or environ.get("EUREKA_PRIVATE_PREVIEW") == "1"):
        raise Rejected("development_practice_required")
    if bounded_goal is not None and (
        not 1 <= len(bounded_goal.strip()) <= 512
        or study
        or failure_visibility
        or method_trial
        or wp01_preview
        or wp03_preview
    ):
        raise Rejected("invalid_bounded_goal")
    if wp01_preview or wp03_preview:
        from eureka.private_runtime import PreviewBuild

        if (
            environ.get("EUREKA_PRIVATE_PREVIEW") != "1"
            or study is None
            or not re.fullmatch(r"preview_[0-9a-f]{12}", environ.get("POSTGRES_DB", ""))
        ):
            raise Rejected("synthetic_preview_required")
        build = PreviewBuild.model_validate_json(
            Path("/run/eureka-preview/build.json").read_bytes()
        )
        if (
            build.work_package != ("WP-03" if wp03_preview else "WP-01")
            or build.freshness != "current"
        ):
            raise Rejected("synthetic_preview_required")
    if wp03_preview:
        if method_trial or failure_visibility or wp01_preview or action_limit != 2:
            raise Rejected("counter_preview_conflict")
        action_limit = 300
    if agenda_goal:
        action_limit = TOTAL_RESOURCES["action"]
    if method_trial and (study is None or study.comparable or failure_visibility):
        raise Rejected("configuration_lab_requires_synthetic_gap")
    if failure_visibility:
        if study is not None or action_limit != 2:
            raise Rejected("visibility_bootstrap_conflict")
        action_limit = visibility.TARGET * 2
    pg = database(environ["POSTGRES_USER"], environ["POSTGRES_PASSWORD"])
    with psycopg.connect(pg) as db:
        db.execute("SELECT pg_advisory_xact_lock(208028)")
        lineage, phase = _one(db.execute("SELECT lineage,phase FROM recovery_control"))
        existing = db.execute("SELECT id FROM project").fetchall()
        if (wp01_preview or wp03_preview) and existing:
            raise Rejected("fresh_authorized_preview_required")
        if phase != "live" or len(existing) > 1:
            raise Rejected("private_installation_not_fresh")
        config = prepare(lineage, bool(existing))
        project = config.ref("project")
        if existing and existing != [(project,)]:
            raise Rejected("private_project_mismatch")
        vault(config, bool(existing))
        if resource_admin and config.resource_admin is None:
            manifest = STATE / "private.json"
            values = json.loads(manifest.read_bytes())
            values["resource_admin"] = {
                "token": secrets.token_urlsafe(48),
                "browser_code": secrets.token_urlsafe(48),
            }
            write_private(manifest, json.dumps(values).encode())
        if existing:
            if agenda_goal and db.execute(
                "SELECT question FROM research_goal WHERE (project_id,id)=(%s,%s)",
                (project, config.ref("goal")),
            ).fetchone() != (agenda_goal,):
                raise Rejected("study_bootstrap_conflict")
            if bounded_goal is not None and db.execute(
                """SELECT g.question,p.profile->>'window_policy_ref' FROM research_goal g JOIN research_pack p
                ON (p.project_id,p.id)=(g.project_id,g.pack_id)
                WHERE (g.project_id,g.id,p.protocol)=(%s,%s,'bounded-study@1')""",
                (project, config.ref("goal")),
            ).fetchone() != (
                bounded_goal,
                PRACTICE if bounded_practice else "development-inputs-only@1",
            ):
                raise Rejected("bounded_bootstrap_conflict")
            if (study is not None or failure_visibility) and db.execute(
                "SELECT manifest_sha256 FROM policy_version WHERE project_id=%s AND version=1",
                (project,),
            ).fetchone() != (
                manifest_digest(
                    study,
                    action_limit,
                    failure_visibility=failure_visibility,
                    method_trial=method_trial,
                    mechanism=bool(agenda_goal),
                    agenda_goal=agenda_goal,
                    agenda_rounds=rounds,
                    counter_environment=counter_environment,
                ),
            ):
                raise Rejected("study_bootstrap_conflict")
            return project
        login(db, API_ROLE, config.api_password.get_secret_value())
        runtime = sql.Identifier(API_ROLE)
        kernel = _one(
            db.execute(
                "SELECT 'eureka_kernel_' || oid FROM pg_database WHERE datname=current_database()"
            )
        )[0]
        db.execute(
            sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(
                sql.Identifier(kernel), runtime
            )
        )
        db.execute(
            sql.SQL("""GRANT SELECT ON alembic_version,recovery_control,deny_pending,deny_confirmation,
                             publication_withdrawal,publication_review,publication_confirmation TO {}""").format(
                runtime
            )
        )
        db.execute(
            sql.SQL("GRANT SELECT ON recovery_binding,decision_scan_progress TO {}").format(runtime)
        )
        db.execute(sql.SQL("GRANT SELECT(id,sha,receipt) ON absent_denial TO {}").format(runtime))
        for purpose, value in (("arp", config.arp_key), ("evidence", config.evidence_key)):
            db.execute(
                sql.SQL("ALTER DATABASE {} SET {} TO {}").format(
                    sql.Identifier(db.info.dbname),
                    sql.Identifier("eureka.key_" + purpose),
                    sql.Literal(hashlib.sha256(value.get_secret_value().encode()).hexdigest()),
                )
            )
        installed = install_project(
            db,
            config,
            source_version(config),
            study,
            action_limit,
            failure_visibility,
            method_trial,
            mechanism=wp03_preview or bool(agenda_goal),
            bounded_goal=bounded_goal,
            bounded_practice=bounded_practice,
            agenda_goal=agenda_goal,
            agenda_rounds=rounds,
            counter_environment=counter_environment,
        )
        if wp01_preview or wp03_preview:
            from eureka.private_foundation_assets import install_preview_code

            install_preview_code(db, config, mechanism=wp03_preview)
        if agenda_goal:
            from eureka.private_foundation_assets import install_agenda_code

            install_agenda_code(db, config)
        return installed


def main() -> None:
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--bounded-goal", help="Authorize a local finite sorting study for this goal"
        )
        parser.add_argument(
            "--bounded-practice", action="store_true", help="enable isolated development practice"
        )
        mode.add_argument(
            "--failure-visibility",
            action="store_true",
            help="install the frozen failure-record rehearsal",
        )
        mode.add_argument(
            "--study", type=StudyInput.model_validate_json, help="public synthetic observation JSON"
        )
        parser.add_argument(
            "--agenda-rounds",
            type=int,
            choices=(1, 2, 3),
            help="Freeze the number of offline counter panels at Development creation (default 1)",
        )
        parser.add_argument(
            "--counter-environment",
            type=CounterEnvironment.model_validate_json,
            help="Freeze a public Development counter environment JSON at project creation",
        )
        parser.add_argument("--action-limit", type=int, choices=(1, 2), default=2)
        parser.add_argument(
            "--agenda-counter-goal",
            help="Development mission using the public --study observations and one offline primary/replication panel",
        )
        parser.add_argument(
            "--wp03-preview", action="store_true", help="seed a fresh WP-03 Preview"
        )
        parser.add_argument(
            "--wp01-preview", action="store_true", help="seed a fresh WP-01 Preview"
        )
        parser.add_argument(
            "--resource-admin",
            action="store_true",
            help="bind a separate Studio access code to the existing synthetic project manager",
        )
        parser.add_argument(
            "--configuration-lab",
            action="store_true",
            help="provision a bounded method lab for an isolated synthetic gap",
        )
        args = parser.parse_args()
        project = bootstrap(
            args.study,
            args.action_limit,
            failure_visibility=args.failure_visibility,
            method_trial=args.configuration_lab,
            resource_admin=args.resource_admin,
            wp01_preview=args.wp01_preview,
            wp03_preview=args.wp03_preview,
            bounded_goal=args.bounded_goal,
            bounded_practice=args.bounded_practice,
            agenda_goal=args.agenda_counter_goal,
            agenda_rounds=args.agenda_rounds,
            counter_environment=args.counter_environment,
        )
        print(f"private_project={project}")
    except psycopg.Error as exc:
        raise SystemExit(
            f"private_bootstrap_failed reason={type(exc).__name__} "
            f"sqlstate={exc.sqlstate} constraint={exc.diag.constraint_name}"
        ) from None
    except (Rejected, ValueError, OSError, BotoCoreError, ClientError) as exc:
        code = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
        raise SystemExit(f"private_bootstrap_failed reason={code}") from None


if __name__ == "__main__":
    main()
