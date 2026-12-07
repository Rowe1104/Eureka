"""Reconcile the live WP-03 slot's permit, meter, role and material records."""

import argparse
import hashlib
import json
from dataclasses import replace
from os import environ
from pathlib import Path
from uuid import UUID, uuid5

from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.foundation_refs import checked_sources
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.private_runtime import Deployment, PreviewBuild


def inspect(project: UUID, candidate: str, manifest: UUID, finding: UUID) -> dict[str, object]:
    build = PreviewBuild.model_validate_json(Path("/run/eureka-preview/build.json").read_bytes())
    host = Deployment.load()
    config = host.config
    if (
        environ.get("EUREKA_PRIVATE_PREVIEW") != "1"
        or build.work_package != "WP-03"
        or build.tested_candidate_sha != candidate
        or project != config.ref("project")
    ):
        raise ValueError("Select the intended private WP-03 slot")
    host.check()
    authority = PostgresResearchFoundation(host.connections.pg, host.store)
    manager = config.context("manager")
    roles = ("researcher", "manager", "program", "replicator", "validator", "counter-reviewer")
    identities = {role: config.ref(role) for role in roles}
    with authority._authorized(manager, Scope.ADMIN) as (db, _, _):
        teams = dict(
            db.execute(
                "SELECT id,team_id FROM actor WHERE id=ANY(%s)", (list(identities.values()),)
            )
        )
        if len(set(teams.values())) != len(roles):
            raise ValueError("Expected distinct teams for the six offline identities")
        (finding_row,) = db.execute(
            """SELECT actor_ref,payload,links FROM research_version
            WHERE (project_id,version_ref,kind)=(%s,%s,'research_finding')""",
            (project, finding),
        ).fetchall()
        reviewer, payload, links = finding_row
        if (
            reviewer != identities["counter-reviewer"]
            or {"role": "research_manifest", "version_ref": str(manifest)} not in links
            or payload["publication_ref"] is not None
            or db.execute(
                "SELECT count(*) FROM evidence_judgment WHERE project_id=%s", (project,)
            ).fetchall()[0][0]
            != 0
        ):
            raise ValueError(
                "Expected the exact private exploratory finding without formal promotion"
            )
        ((code, source_versions),) = db.execute(
            """SELECT (payload->'code'->>'artifact_ref')::uuid,payload->'data_versions'
            FROM research_version
            WHERE (project_id,version_ref,kind)=(%s,%s,'research_manifest')""",
            (project, manifest),
        ).fetchall()
        (source,) = (UUID(version) for version in source_versions)

        rows = db.execute(
            """SELECT ci.cohort,ci.run_id,cm.calls,cm.visits,cm.output,l.actor_id,
                      p.id,p.state,t.state,m.id,m.protocol,m.phase,k.task_type,
                      a.id,a.object_version,a.sha256,a.byte_length,a.media_type,a.schema_id,
                      ra.receipt_ref,ra.actor_ref,t.id,t.workflow_id,t.revision,t.formal,
                      i.id,i.package
            FROM counter_invocation ci
            JOIN counter_measurement cm USING (project_id,run_id,manifest_ref,cohort)
            JOIN run r ON (r.project_id,r.id)=(ci.project_id,ci.run_id)
            JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
            JOIN task t ON (t.project_id,t.id)=(r.project_id,r.task_id)
            JOIN research_permit p ON (p.project_id,p.consumed_run)=(r.project_id,r.id)
            JOIN decision_task d ON (d.project_id,d.task_id,d.intent_id)=(p.project_id,p.task_id,p.intent_ref)
                AND d.task_id=t.id
            JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
                AND i.status='compiled'
            JOIN research_append ra ON (ra.project_id,ra.version_ref)=(ci.project_id,ci.manifest_ref)
                AND ra.payload->'counter_result'->>'run_ref'=ci.run_id::text
            JOIN approved_method m ON (m.project_id,m.id)=(ci.project_id,
                (ra.payload->'counter_result'->>'method_ref')::uuid)
            JOIN research_template k ON (k.project_id,k.method_id,k.id)=(m.project_id,m.id,
                (i.package->>'template')::uuid)
            JOIN artifact_version a ON (a.project_id,a.id)=(r.project_id,
                (ra.payload->'counter_result'->>'artifact_ref')::uuid) AND a.producer_run=r.id
            WHERE (ci.project_id,ci.manifest_ref)=(%s,%s) ORDER BY ci.cohort""",
            (project, manifest),
        ).fetchall()
        if [row[0] for row in rows] != ["primary", "replication"]:
            raise ValueError("Expected two individually permitted, metered and scored invocations")
        counts = db.execute(
            """SELECT (SELECT count(*) FROM counter_invocation WHERE project_id=%s),
                      (SELECT count(*) FROM counter_measurement WHERE project_id=%s),
                      (SELECT count(*) FROM research_append WHERE project_id=%s)""",
            (project, project, project),
        ).fetchall()
        if counts != [(2, 2, 2)]:
            raise ValueError("Duplicate or missing invocation, measurement or receipt")
        uses = {}
        report = []
        prior = None
        for row in rows:
            (
                cohort,
                run,
                calls,
                visits,
                raw,
                executor,
                permit,
                permit_state,
                task_state,
                method,
                protocol,
                phase,
                template,
                artifact,
                version,
                sha,
                size,
                media,
                schema,
                receipt,
                scorer,
                task,
                workflow,
                revision,
                formal,
                intent,
                package,
            ) = row
            expected_executor, expected_template, expected_visits = (
                ("program", "counter_panel", 4800)
                if cohort == "primary"
                else ("replicator", "counter_replication", 4950)
            )
            if (
                executor != identities[expected_executor]
                or scorer != identities["validator"]
                or (permit_state, task_state, protocol, phase, template)
                != ("CONSUMED", "ACCEPTED", "counter-intervention@1", "pilot", expected_template)
                or (calls, visits) != (150, expected_visits)
                or formal
                or package["discriminator"] != str(manifest)
                or package["method"] != str(method)
                or package["depends_on"] != ([str(prior[0])] if prior else [])
            ):
                raise ValueError(f"Unexpected authority or accounting for {cohort}")
            parents = db.execute(
                """SELECT predecessor,condition FROM dependency
                WHERE (project_id,workflow_id,revision,successor)=(%s,%s,%s,%s)""",
                (project, workflow, revision, task),
            ).fetchall()
            if parents != ([(prior[1], "success")] if prior else []):
                raise ValueError(f"Unexpected materialized dependency for {cohort}")
            prior = (intent, task)
            ledger = db.execute(
                """SELECT a.unit_ref,l.kind,l.amount,l.unknown_delta,l.spent_delta
                FROM budget_ledger l JOIN budget_account a
                    ON (a.project_id,a.id)=(l.project_id,l.account_id)
                WHERE (l.project_id,l.run_id)=(%s,%s) AND a.kind='resource'
                ORDER BY a.unit_ref,l.kind""",
                (project, run),
            ).fetchall()
            for unit, amount in (("action", calls), ("world_tick", visits)):
                entries = [entry[1:] for entry in ledger if entry[0] == unit]
                if entries != [
                    ("release", 0, 0, 0),
                    ("reserve", amount, 0, 0),
                    ("settle", amount, -amount, amount),
                    ("unknown", amount, amount, 0),
                ]:
                    raise ValueError(
                        f"Missing exact unknown-to-spent transition for {cohort}/{unit}"
                    )
            uses[cohort] = (MaterialObject(artifact, version, sha, size, media, schema), raw)
            report.append(
                dict(
                    cohort=cohort,
                    run=run,
                    intent=intent,
                    task=task,
                    dependencies=parents,
                    permit=permit,
                    method=method,
                    receipt=receipt,
                    calls=calls,
                    visits=visits,
                    ledger=ledger,
                    artifact=artifact,
                    version=version,
                    sha256=sha,
                    bytes=size,
                )
            )

    for cohort, (material, raw) in uses.items():
        other = uses["replication" if cohort == "primary" else "primary"][0]
        judge = replace(config.context("validator"), grant=uuid5(manifest, "validator/" + cohort))
        with authority._authorized(judge, Scope.RESEARCH_READ) as (db, _, _):
            granted = db.execute(
                "SELECT artifact_id FROM grant_input WHERE (project_id,grant_id)=(%s,%s)",
                (project, judge.grant),
            ).fetchall()
            expected_ids = {source, code, material.id}
            if {row[0] for row in granted} != expected_ids:
                raise ValueError(f"{cohort} scorer has a different material selection")
            checked_sources(db, judge, sorted(expected_ids))
            try:
                checked_sources(db, judge, [other.id])
            except Rejected as error:
                if str(error) != "material_scope":
                    raise
            else:
                raise ValueError(f"{cohort} scorer can read the other cohort's delivery")
        actual = host.store.read(project, material).encode()
        expected = {key: value for key, value in raw.items() if not key.endswith("_ticks")}
        expected["visits"] = sum(value for key, value in raw.items() if key.endswith("_ticks"))
        if (
            json.loads(actual) != expected
            or len(actual) != material.length
            or hashlib.sha256(actual).hexdigest() != material.sha256
        ):
            raise ValueError(f"{cohort} delivery does not match its exact S3 pin and meter record")

    return {
        "project": project,
        "tested_candidate_sha": candidate,
        "finding_ref": finding,
        "migration": sorted(host.heads),
        "identities": identities,
        "teams": {role: teams[actor] for role, actor in identities.items()},
        "cohorts": report,
        "cross_cohort_material_denied": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate")
    parser.add_argument("manifest", type=UUID)
    parser.add_argument("finding", type=UUID)
    args = parser.parse_args()
    print(
        json.dumps(inspect(args.project, args.candidate, args.manifest, args.finding), default=str)
    )


if __name__ == "__main__":
    main()
