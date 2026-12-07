"""Seed the two synthetic counter questions through the candidate's private DARE commands."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from psycopg.rows import dict_row

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.claims import ClaimDraft, Visibility
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.domain.research import Coverage, Goal
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_research import PostgresResearch
from eureka.dare.postgres_research_foundation import PostgresResearchFoundation
from eureka.dare.research_foundation import (
    Arm,
    CodeSnapshot,
    ContextManifest,
    EvidenceProfile,
    ExperimentPlan,
    HypothesisReview,
    Link,
    ManifestReceipt,
    MechanismHypothesis,
    Payload,
    Prediction,
    Program,
    ResearchDraft,
    ResearchFinding,
    ResearchManifest,
    ResearchUnit,
)
from eureka.material_buckets import MATERIALS
from eureka.private_config import objects
from eureka.private_foundation_assets import CODE, CODE_BYTES, CODE_NAME
from eureka.private_runtime import Deployment, PreviewBuild
from eureka.private_study_setup import StudyInput

CLAIM_SCOPE = "Private synthetic integer counter; one repeated pair"


@dataclass(frozen=True)
class Inputs:
    """References from authorized creation of the synthetic goal, claim and source artifacts."""

    goal: UUID
    goal_event: UUID
    goal_created: datetime
    account: UUID
    source: UUID
    code: CodeSnapshot
    claim: UUID
    claim_version: UUID
    claim_scope: str


def seed(
    foundation: PostgresResearchFoundation,
    context: Callable[[str, int], CommandContext],
    inputs: Inputs,
    run_counter: Callable[[], str],
) -> dict[str, UUID]:
    versions: dict[str, UUID] = {}
    edges: dict[str, Link] = {}

    def write(
        label: str,
        payload: Payload,
        *parents: str,
        revision: int = 1,
        record: str | None = None,
    ) -> UUID:
        kind = payload.kind
        stable_id = inputs.goal if kind == "program" else uuid5(inputs.goal, record or label)
        sources = (
            (inputs.source, inputs.code.artifact_ref)
            if kind == "research_manifest"
            else (inputs.source,)
        )
        draft = ResearchDraft(
            goal_ref=inputs.goal,
            record_id=stable_id,
            source_refs=sources,
            links=tuple(edges[parent] for parent in parents),
            payload=payload,
        )
        if isinstance(payload, ResearchManifest):
            wrong_digest = "0" * 64 if inputs.code.sha256 != "0" * 64 else "1" * 64
            wrong_code = inputs.code.model_copy(update={"sha256": wrong_digest})
            bad = draft.model_copy(
                update={
                    "record_id": uuid5(inputs.goal, "invalid digest"),
                    "payload": payload.model_copy(update={"code": wrong_code}),
                }
            )
            try:
                foundation.freeze_research_manifest(context("invalid code digest", 0), bad)
            except Rejected as exc:
                if str(exc) != "snapshot_digest_mismatch":
                    raise
            else:
                raise ValueError("A manifest with the wrong code digest was accepted")
        ctx = context(label, revision - 1)
        cmd = (
            foundation.freeze_research_manifest
            if kind == "research_manifest"
            else foundation.record_research_version
        )
        ref = cmd(ctx, draft)
        if cmd(ctx, draft) != ref:
            raise ValueError(f"Command replay changed the version for {label}")
        versions[label] = ref
        edges[label] = Link(role=kind, version_ref=ref)
        return ref

    scope = CLAIM_SCOPE
    first = "Does duplicating one input change the count?"
    second = "Does exchanging two input positions change the count?"
    write("program", Program(scope=scope, category="primary", account_refs=(inputs.account,)))
    for label, question in (("duplicates", first), ("ordering", second)):
        write(
            label,
            ResearchUnit(question=question, phenomenon="A fixed integer stream yields one count."),
            "program",
        )
    write(
        "context",
        ContextManifest(
            event_ref=inputs.goal_event,
            retrieved_at=inputs.goal_created,
            query="Read the authorized counter input for this goal",
            counterexamples=(),
            inclusion="Approved synthetic counter source version",
            exclusion="Other projects and hidden material",
            visible_summary="Synthetic count observation",
            exposure="Exploratory fixture, visible to its author",
            limit=1,
        ),
        "duplicates",
    )
    main = "Appending a second copy increases the count by one."
    rival = "Appending a second copy leaves the count unchanged."
    hypothesis = MechanismHypothesis(
        mechanism="Increment an integer accumulator for every input.",
        inputs=("Sequence of integers",),
        states=("Integer accumulator initially zero",),
        operations=("Increment on read",),
        outputs=("Final count",),
        measurable_properties=("Count after appending a duplicate",),
        scope=scope,
        prediction=main,
        alternatives=(Prediction(explanation="Count distinct inputs", prediction=rival),),
        falsifier=rival,
        interventions=("Duplicate the sole input",),
        held_conditions=("Same initial state and value",),
        independence="Replays of this input form one unit.",
        prior_difference="unknown",
        resources=("Local CPU only",),
        methods=("counter@1",),
    )
    write("hypothesis-v1", hypothesis, "duplicates", "context", record="accumulation")
    write(
        "review",
        HypothesisReview(
            generator="Synthetic fixture author",
            reviewer="Same fixture author, structural check only",
            structure="Both state transitions are specified",
            sources="Approved synthetic observation",
            discrimination="One repeated input separates the predictions",
            duplication="No novelty search",
            feasibility="Two inputs fit the fixture",
            rebuttal="The distinct-input mechanism predicts no change",
            disposition="revise",
            reason="Bound the prediction to exactly two equal inputs",
        ),
        "hypothesis-v1",
    )
    write(
        "hypothesis-v2",
        hypothesis.model_copy(update={"scope": scope + "; length exactly two"}),
        "duplicates",
        "context",
        record="accumulation",
        revision=2,
    )
    write(
        "alternative",
        MechanismHypothesis(
            **{
                **hypothesis.model_dump(),
                "mechanism": "Add each value to a set and return the set size.",
                "states": ("Initially empty set",),
                "operations": ("Insert into set",),
                "prediction": rival,
                "alternatives": (Prediction(explanation="Count all inputs", prediction=main),),
                "falsifier": main,
            }
        ),
        "duplicates",
        "context",
    )
    write(
        "plan",
        ExperimentPlan(
            mode="exploratory",
            arms=(
                Arm(name="single", allocation="One synthetic stream", intervention="Read once"),
                Arm(name="duplicate", allocation="Same stream", intervention="Read twice"),
            ),
            predictions=(main, rival),
            held_conditions=("Input value", "Initial state"),
            controls=("Single input",),
            independent_unit="A distinct input stream, shared across the two arms",
            sample="One synthetic stream",
            denominator="One pair",
            blinding="Unblinded fixture",
            metrics=("Difference in output count",),
            scoring="Subtract single from duplicate",
            effect="One count",
            analysis="Report the paired integer difference",
            criteria="One favors accumulation; zero favors deduplication",
            missing="Retain missing pair as inconclusive",
            multiplicity="One exploratory contrast",
            stopping="Stop after the pair",
            resources=("Local CPU only",),
            method_version="counter@1",
        ),
        "hypothesis-v2",
    )
    write(
        "profile",
        EvidenceProfile(
            claim_ref=inputs.claim,
            claim_class="prediction",
            scope=inputs.claim_scope,
            required=("E3",),
            independence="New input and independent scorer",
            held_conditions=("Scoring rule",),
            comparisons=("Accumulation versus deduplication",),
            supports="Preregistered prediction matches a held-out input",
            challenges="Held-out result contradicts the prediction",
            inconclusive="Exploratory or absent independent scoring",
            statistics="Report numerator and denominator without extrapolation",
            minimum_units=1,
        ),
        "plan",
    )
    manifest = write(
        "manifest",
        ResearchManifest(
            code=inputs.code,
            environment="Private synthetic Preview",
            dependencies="Python standard library",
            model_version="unknown",
            prompt_version="unknown",
            data_versions=(inputs.source,),
            seeds=("Deterministic input; no randomness",),
            method_version="counter@1",
            protocol_version="exploratory-count@1",
            scoring_version="paired-difference@1",
            resources=("Local CPU only",),
            snapshot_ref=None,
        ),
        "plan",
        "profile",
    )
    receipt = ManifestReceipt(
        actual_versions=(inputs.code.object_version,),
        cost_units="unknown",
        result=run_counter(),
        fault=None,
        source_refs=(inputs.source, inputs.code.artifact_ref),
    )
    ctx = context("manifest-receipt", 0)
    receipt_ref = foundation.append_manifest_receipt(ctx, manifest, receipt)
    if foundation.append_manifest_receipt(ctx, manifest, receipt) != receipt_ref:
        raise ValueError("Manifest receipt replay changed its identity")
    versions["receipt"] = receipt_ref
    write(
        "finding",
        ResearchFinding(
            finding_type="method",
            outcome="derived",
            summary="A repeated-value pair distinguishes the two synthetic counting rules.",
            claim_version_ref=inputs.claim_version,
            knowledge_version_ref=None,
            analysis_ref=None,
            novelty_search="unknown",
            value="Reusable two-input diagnostic",
            limits=("One exploratory synthetic stream",),
            reuse=("Keep the initial state fixed",),
            contributions=("Fixture author: proposed the discriminating pair",),
        ),
        "duplicates",
        "manifest",
    )
    return versions


def exported_version(row: dict[str, Any]) -> dict[str, Any]:
    if row["kind"] != "research_finding":
        return row
    if row["payload"]["publication_ref"] is not None:
        raise ValueError("Expected the synthetic finding to remain private")
    return {**row, "publication_state": "private"}


def export(
    foundation: PostgresResearchFoundation,
    staff: CommandContext,
    inputs: Inputs,
    legacy: UUID,
    versions: dict[str, UUID],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # This oracle uses the exact IDs of the fixture. No production projection or HTTP data is used.
    expected_versions = set(versions.values()) - {versions["receipt"]}
    sources = {}
    goals = []
    with foundation._authorized(staff, Scope.RESEARCH_READ) as (db, _, _):
        with db.cursor(row_factory=dict_row) as cur:
            for goal in (legacy, inputs.goal):
                cur.execute(
                    "SELECT question FROM research_goal WHERE project_id=%s AND id=%s",
                    (staff.project, goal),
                )
                (root,) = cur.fetchall()
                cur.execute(
                    """SELECT v.*, EXISTS(SELECT FROM research_append w WHERE
                    (w.project_id,w.version_ref)=(v.project_id,v.version_ref) AND w.operation='withdraw') AS withdrawn
                    FROM research_version v WHERE (v.project_id,v.goal_ref)=(%s,%s)""",
                    (staff.project, goal),
                )
                records = [exported_version(row) for row in cur.fetchall()]
                wanted = expected_versions if goal == inputs.goal else set()
                if {row["version_ref"] for row in records} != wanted or any(
                    row["withdrawn"] for row in records
                ):
                    raise ValueError("Persisted versions differ from the live fixture inventory")
                cur.execute(
                    """SELECT version_ref AS manifest_version_ref,receipt_ref,sequence,recorded_at,payload,source_refs
                    FROM research_append WHERE project_id=%s AND version_ref=ANY(%s::uuid[]) AND operation='receipt'""",
                    (staff.project, list(wanted)),
                )
                receipts = cur.fetchall()
                if {row["receipt_ref"] for row in receipts} != (
                    {versions["receipt"]} if wanted else set()
                ):
                    raise ValueError("Persisted receipts differ from command replay results")
                for row in [*records, *receipts]:
                    row["recorded_at"] = row["recorded_at"].isoformat()
                    for src in row["source_refs"]:
                        if src["visibility"] != "public":
                            raise ValueError("Expected project-visible synthetic fixture sources")
                        sources[src["id"]] = src
                goals.append(
                    {
                        "item": {
                            "goal_ref": goal,
                            "title": root["question"],
                            "program_version_ref": versions["program"] if wanted else None,
                        },
                        "records": records,
                        "receipts": receipts,
                    }
                )
            cur.execute(
                "SELECT id,object_version,sha256,byte_length FROM artifact_version WHERE project_id=%s AND id=ANY(%s::uuid[])",
                (staff.project, list(sources)),
            )
            objects_to_check = cur.fetchall()
    if (
        set(sources) != {str(inputs.source), str(inputs.code.artifact_ref)}
        or len(objects_to_check) != 2
    ):
        raise ValueError("Expected distinct code and observation artifacts")
    with closing(objects()) as s3:
        for row in objects_to_check:
            src = sources[str(row["id"])]
            if (row["object_version"], row["sha256"]) != (src["version"], src["sha256"]):
                raise ValueError("Frozen source reference differs from the material registry")
            blob = s3.get_object(
                Bucket=MATERIALS,
                Key=f"{staff.project}/{row['id']}",
                VersionId=row["object_version"],
            )
            with closing(blob["Body"]) as body:
                data = body.read(row["byte_length"] + 1)
            if (blob["VersionId"], len(data), hashlib.sha256(data).hexdigest()) != (
                row["object_version"],
                row["byte_length"],
                row["sha256"],
            ):
                raise ValueError("S3 version, length or digest differs from PostgreSQL")
    return goals, objects_to_check


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("candidate")
    args = parser.parse_args()
    build = PreviewBuild.model_validate_json(Path("/run/eureka-preview/build.json").read_bytes())
    if (
        os.environ.get("EUREKA_PRIVATE_PREVIEW") != "1"
        or build.work_package != "WP-01"
        or build.tested_candidate_sha != args.candidate
        or build.freshness != "current"
    ):
        raise ValueError("Expected the selected synthetic WP-01 Preview")
    host = Deployment.load()
    config, pg = host.config, host.connections.pg
    if config.ref("project") != args.project:
        raise ValueError("Expected the selected Preview project")

    def context(label: str, expected: int = 0) -> CommandContext:
        return config.context("manager", "wp01/" + label, expected)

    foundation = PostgresResearchFoundation(pg, host.store)
    code = foundation.code_snapshot(context("code"), config.ref(CODE_NAME))
    with closing(objects()) as s3:
        blob = s3.get_object(
            Bucket=MATERIALS,
            Key=f"{args.project}/{code.artifact_ref}",
            VersionId=code.object_version,
        )
        with closing(blob["Body"]) as body:
            raw = body.read(len(CODE_BYTES) + 1)
        if (
            raw != CODE_BYTES
            or blob["VersionId"] != code.object_version
            or hashlib.sha256(raw).hexdigest() != code.sha256
        ):
            raise ValueError("S3 code archive differs from the pinned synthetic source")

    source = config.ref("study/source")
    with foundation._authorized(context("input"), Scope.RESEARCH_READ) as (db, _, _):
        (material,) = db.execute(
            """SELECT id,object_version,sha256,byte_length,media_type,schema_id FROM artifact_version
            WHERE (project_id,id)=(%s,%s) AND visibility='public'""",
            (args.project, source),
        ).fetchall()
    observation = StudyInput.model_validate_json(
        host.store.read(args.project, MaterialObject(*material))
    )
    goal = config.ref("wp01/goal")
    event = PostgresResearch(pg).create_goal(
        context("goal"),
        Goal(
            goal,
            "What changes a synthetic sequence count?",
            config.ref("study/pack"),
            (Coverage("synthetic-counter@1", "initial", config.created, source, "counter@1"),),
        ),
    )
    claims = PostgresClaims(pg)
    claim, _ = claims.register_claim(
        context("claim"),
        ClaimDraft(
            goal_id=goal,
            family_ref=config.ref("wp01/family"),
            statement="Counting all inputs retains duplicates.",
            prediction="Duplicating one value increases the count by one.",
            scope=CLAIM_SCOPE,
            alternative="Count distinct inputs",
            discriminator="Difference after duplicating the sole value",
            reason="Private WP-01 engineering fixture",
            source_refs=(code.artifact_ref,),
            visibility=Visibility.RESTRICTED,
        ),
    )
    history = claims.claim_history(context("claim history"), claim)
    inputs = Inputs(
        goal,
        event,
        config.created,
        config.ref("study/budget/action"),
        source,
        code,
        claim,
        history.revisions[0].version_ref,
        history.revisions[0].scope,
    )

    def run_counter() -> str:
        # Only the immutable built-in program is executable; its archived bytes were verified above.
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                CODE
                + "\nimport sys\nx = int(sys.argv[1])\nprint(count_items([x]), count_items([x, x]))",
                str(observation.previous),
            ],
            check=True,
            text=True,
            capture_output=True,
            timeout=5,
        )
        if result.stdout.strip() != "1 2":
            raise ValueError("Unexpected output from the frozen counter")
        return "Synthetic single=1, duplicate=2; exploratory paired difference=1"

    versions = seed(foundation, context, inputs, run_counter)
    goals, artifacts = export(
        foundation, config.context("staff"), inputs, config.ref("goal"), versions
    )
    print(
        json.dumps(
            dict(
                project_id=args.project,
                tested_candidate_sha=args.candidate,
                goals=goals,
                artifacts=artifacts,
            ),
            default=str,
        )
    )


if __name__ == "__main__":
    main()
