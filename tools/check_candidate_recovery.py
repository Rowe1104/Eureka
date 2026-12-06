"""Exercise the completed disposable private ARP project with the DEV-027 recovery tools."""

import json
import sys
from contextlib import closing
from dataclasses import replace
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import boto3
import psycopg
from alembic.config import Config
from cryptography.fernet import Fernet

from eureka.dare.domain.authority import Consent, Rejected, Scope
from eureka.dare.global_operations import GlobalOperations
from eureka.deny_ledger import IndependentLedger
from eureka.disaster_recovery import recover, retire
from eureka.material_buckets import provision
from eureka.paired_backup import Pair, new_target
from eureka.private_config import Connections, PrivateConfig, database, objects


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
    config = PrivateConfig.load()
    source = database(environ["POSTGRES_USER"], environ["POSTGRES_PASSWORD"])
    vault = Connections.runtime(config).vault
    key = config.vault_key.get_secret_value().encode()
    ledger = IndependentLedger(source, vault, config.lineage, key)
    if phase == "stop":
        stop(config, source, ledger)
        return
    assert phase == "recover"
    operator = config.context("dr-operator")
    reviewer = config.context("dr-reviewer")
    endpoint = "http://restore-objects:8333"
    with (
        TemporaryDirectory() as directory,
        closing(objects()) as original,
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
        pair = Pair(Path(directory), uuid4(), Fernet.generate_key())
        pair.backup(source, original, ledger)
        incident = retire(source, ledger)
        target = new_target(source, Config("alembic.ini"))
        provision(restored)
        report = recover(pair, target, restored, ledger, incident, material_reader=reader)
        assert report["objects"] == 2 and report["residual_unknown"] == 0
        fresh = GlobalOperations(target)
        target_ledger = IndependentLedger(target, vault, config.lineage, key)
        generation = int(str(report["generation"]))
        review = replace(reviewer, global_generation=generation, expected_version=generation)
        apply = replace(operator, global_generation=generation, expected_version=generation)
        approval = fresh.approve_resume(review, "isolated candidate verification", target_ledger)
        fresh.resume_all(replace(apply, command_id=uuid4()), approval, target_ledger)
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
