"""Project-locked reads of private method authority at decision, claim and invocation."""

import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection

from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.postgres_budget import Entry, _post, settle_evidence
from eureka.research_sdk.private_method import declaration


def result_digest(output: dict[str, Any]) -> str:
    if type(output.get("count")) is not int:
        raise Rejected("method_result_required")
    return hashlib.sha256(json.dumps({"count": output["count"]}).encode()).hexdigest()


def meter_attempt(db: Connection, ctx: CommandContext, run: UUID, policy: UUID) -> None:
    # One unit buys one launch of the bounded fixture suite, including a failed launch.
    rows = db.execute(
        """SELECT a.id,r.remaining-r.unknown_held,r.closed,
            a.starts_at<=clock_timestamp() AND clock_timestamp()<a.ends_at FROM reservation r
        JOIN budget_account a ON (a.project_id,a.id)=(r.project_id,r.account_id)
        WHERE r.project_id=%s AND r.run_id=%s AND a.kind='resource' AND a.unit_ref='method_attempt'
        ORDER BY a.id FOR UPDATE OF a,r""",
        (ctx.project, run),
    ).fetchall()
    if not rows or any(
        closed or not active or remaining < 1 for _, remaining, closed, active in rows
    ):
        raise Rejected("method_budget_required")
    for account, *_ in rows:
        db.execute(
            "UPDATE reservation SET unknown_held=unknown_held+1 WHERE project_id=%s AND run_id=%s AND account_id=%s",
            (ctx.project, run, account),
        )
        _post(db, ctx, policy, run, account, Entry("unknown", run, 1, unknown=1))
        evidence = uuid4()
        db.execute("SELECT method_meter_evidence(%s,%s,%s)", (run, account, evidence))
        settle_evidence(db, ctx, policy, evidence)


def permitted(db: Connection, project: UUID, package: dict[str, Any]) -> bool:
    stage = package.get("method_stage")
    if stage is None:
        return True
    row = db.execute(
        """SELECT h.state FROM method_candidate c JOIN method_history h
        ON (h.project_id,h.version_id)=(c.project_id,c.id)
        WHERE c.project_id=%s AND c.id=%s AND c.policy_id=%s AND c.intent_id=%s
        AND c.spec->>'spec_sha256'=%s ORDER BY h.ordinal DESC LIMIT 1""",
        (
            project,
            package["method"],
            package["policy"],
            package["method_gap"],
            package["method_sha256"],
        ),
    ).fetchone()
    return bool(
        row
        and row[0]
        in {
            "trial": ("SANDBOX_READY",),
            "pilot": ("PILOT_APPROVED", "FORMAL_APPROVED"),
            "formal": ("FORMAL_APPROVED",),
        }.get(stage, ())
    )


def task_package(db: Connection, project: UUID, task: UUID) -> dict[str, Any]:
    row = db.execute(
        """SELECT i.package FROM decision_task d JOIN research_intent i
        ON (i.project_id,i.id)=(d.project_id,d.intent_id)
        WHERE d.project_id=%s AND d.task_id=%s AND i.package ? 'method_stage'""",
        (project, task),
    ).fetchone()
    return row[0] if row else {}


def version_for_run(db: Connection, project: UUID, task: UUID) -> tuple[UUID, str, dict[str, Any]]:
    pkg = task_package(db, project, task)
    if not pkg.get("method_stage") or not permitted(db, project, pkg):
        raise Rejected("method_not_active")
    row = db.execute(
        "SELECT method_id,spec,bundle FROM method_candidate WHERE project_id=%s AND id=%s",
        (project, pkg["method"]),
    ).fetchone()
    if not row:
        raise Rejected("method_not_active")
    method, spec, bundle = row
    version = UUID(pkg["method"])
    if spec != declaration(project, version, method, pkg["protocol"], bundle):
        raise Rejected("method_plan_mismatch")
    return version, pkg["method_stage"], bundle
