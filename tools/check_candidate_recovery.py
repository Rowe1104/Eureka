"""Exercise the completed disposable private ARP project with the DEV-027 recovery tools."""

import json
import re
import sys
from contextlib import closing
from dataclasses import replace
from os import environ, fsync, umask
from pathlib import Path

import boto3
import psycopg
from alembic.config import Config
from cryptography.fernet import Fernet, InvalidToken
from psycopg.conninfo import make_conninfo

from eureka.dare.domain.authority import Consent, Rejected, Scope
from eureka.dare.global_operations import GlobalOperations
from eureka.deny_ledger import IndependentLedger
from eureka.disaster_recovery import recover, retire
from eureka.material_buckets import provision
from eureka.paired_backup import Pair, new_target
from eureka.private_config import Connections, PrivateConfig, database, objects

ARCHIVE = Path("/run/m4-archive")
KEY_FILE = Path("/run/m4-key/backup.key")


def record(path: Path, data: bytes) -> None:
    with path.open("xb") as output:
        output.write(data)
        output.flush()
        fsync(output.fileno())


def stop(config: PrivateConfig, source: str, ledger: IndependentLedger) -> None:
    ops = GlobalOperations(source)
    operator = config.context("dr-operator")
    reviewer = config.context("dr-reviewer")
    # These two separately scoped governance identities exist only on the disposable drill.
    # Neither browser nor study bindings acquire the global stop capability.
    for name, ctx in (("dr-operator", operator), ("dr-reviewer", reviewer)):
        with psycopg.connect(source) as db:
            db.execute(
                "INSERT INTO actor(id,team_id,kind,may_create_project,may_stop_all) "
                "VALUES (%s,%s,'governance',false,true)",
                (ctx.actor, config.ref(name + "/team")),
            )
        ops.issue_grant(
            config.context("manager", "provision " + name),
            Consent(ctx.grant, ctx.actor, 1, (Scope.READ, Scope.ADMIN), config.expires),
        )
    ops.stop_all(operator, ledger)
    history = ledger.history()
    assert sorted(entry.kind.value for entry in history.entries) == ["revoke", "stop_all"]
    try:
        ops.current_policy(replace(config.context("staff"), global_generation=1))
    except Rejected as exc:
        assert str(exc) == "gate_closed"
    else:
        raise AssertionError("stopped project still serves research")


def main(phase: str) -> None:
    umask(0o077)
    config = PrivateConfig.load()
    source = database(environ["POSTGRES_USER"], environ["POSTGRES_PASSWORD"])
    vault = Connections.runtime(config).vault
    key = config.vault_key.get_secret_value().encode()
    ledger = IndependentLedger(source, vault, config.lineage, key)
    if phase == "stop":
        stop(config, source, ledger)
        return
    pair_id = config.ref("dr-pair")
    if phase == "archive":
        backup_key = Fernet.generate_key()
        record(KEY_FILE, backup_key)
        pair = Pair(ARCHIVE, pair_id, backup_key)
        with closing(objects()) as original:
            pair.backup(source, original, ledger)
        # Persist the destination before retirement, so a fresh process can resume the same pair.
        with psycopg.connect(new_target(source, Config("alembic.ini"))) as db:
            record(ARCHIVE / "target", db.info.dbname.encode())
        retire(source, ledger)
        return
    assert phase in ("wrong-key", "recover")
    pair = Pair(ARCHIVE, pair_id, KEY_FILE.read_bytes())
    target_name = (ARCHIVE / "target").read_text()
    assert re.fullmatch(r"eureka_restore_[0-9a-f]{32}", target_name)
    target = make_conninfo(source, dbname=target_name)
    incident = retire(source, ledger)
    operator = config.context("dr-operator")
    reviewer = config.context("dr-reviewer")
    endpoint = "http://restore-objects:8333"
    with (
        closing(boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")) as restored,
        closing(
            boto3.client(
                "s3",
                endpoint_url=endpoint,
                region_name="us-east-1",
                aws_access_key_id=environ["MATERIAL_ACCESS_KEY"],
                aws_secret_access_key=environ["MATERIAL_SECRET_KEY"],
            )
        ) as reader,
    ):
        if phase == "wrong-key":
            try:
                recover(
                    Pair(ARCHIVE, pair_id, Fernet.generate_key()),
                    target,
                    restored,
                    ledger,
                    incident,
                    material_reader=reader,
                )
            except InvalidToken:
                with psycopg.connect(target) as db:
                    assert db.execute(
                        "SELECT state,phase FROM global_gate,recovery_control"
                    ).fetchone() == ("stopped", "loading")
                print("M4 retired source: wrong key refused; destination remains locked")
                return
            raise AssertionError("incorrect archive key accepted")
        provision(restored)
        report = recover(pair, target, restored, ledger, incident, material_reader=reader)
        assert report["objects"] == 2 and report["residual_unknown"] == 0
        fresh = GlobalOperations(target)
        target_ledger = IndependentLedger(target, vault, config.lineage, key)
        generation = int(str(report["generation"]))
        review = replace(reviewer, global_generation=generation, expected_version=generation)
        apply = replace(operator, global_generation=generation, expected_version=generation)
        with psycopg.connect(target) as db:
            gate = db.execute("SELECT state,generation FROM global_gate").fetchone()
        if gate == ("stopped", generation):
            approval = fresh.approve_resume(
                review, "isolated candidate verification", target_ledger
            )
            fresh.resume_all(
                replace(apply, command_id=config.ref("dr-resume")), approval, target_ledger
            )
        assert fresh.current_policy(replace(operator, global_generation=generation + 1))
        try:
            fresh.current_policy(config.context("staff"))
        except Rejected as exc:
            assert str(exc) == "stale_generation"
        else:
            raise AssertionError("pre-stop staff generation accepted by restored target")
        with psycopg.connect(target) as db:
            assert db.execute("SELECT count(*) FROM arp_token").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM run WHERE state='closed'").fetchone() == (1,)
            assert db.execute("SELECT count(*) FROM deny_confirmation").fetchone() == (2,)
            report = db.execute("SELECT report FROM recovery_control").fetchall()[0][0]
            assert report["rto_seconds"] >= report["verification_seconds"] > 0
        print("M4 paired recovery", json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1])
