"""Formal support for versioned programs requires a prospective binding to actual EVP output."""

from uuid import UUID

from psycopg import Connection

from eureka.dare.arp_access import Fields
from eureka.dare.domain.authority import CommandContext, Rejected
from eureka.dare.domain.claims import AnalysisMode, Assessment, JudgmentSpec
from eureka.dare.foundation_refs import checked_sources, version_ancestry
from eureka.dare.research_foundation import EvidenceProfile, ExperimentPlan, ResearchManifest


def check_frozen_criteria(
    archive: Fields,
    profile: EvidenceProfile,
    experiment: ExperimentPlan,
    manifest: ResearchManifest,
) -> None:
    """Only the frozen paired-counter vocabulary has an implemented evaluator in v1."""
    plan, bindings, objects = archive["plan"], archive["bindings"], archive["objects"]
    effect, error, comparator = (
        plan["effect_rule_ref"],
        plan["error_control_ref"],
        plan["comparator_ref"],
    )
    conditions, scorer = bindings["conditions"], bindings["scorer"]
    exposure, units = plan["exposure_ledger_ref"], plan["unit_rule_ref"]
    allocation, sampling = plan["holdout_allocation_rule_ref"], plan["sampling_plan_ref"]
    claim = objects[plan["claim_ref"]]
    if (
        not isinstance(claim, dict)
        or claim.get("claim_version_ref") != str(profile.claim_version_ref)
        or claim.get("scope") != profile.scope
    ):
        raise Rejected("claim_version_mismatch")
    # Every reference below resolves through this immutable archive, including the numeric
    # threshold, error control, allocation, holdout and fixed stopping rules.
    required = {
        "supports": effect,
        "challenges": effect,
        "inconclusive": effect,
        "statistics": error,
        "comparisons": (comparator, plan["comparison_family_ref"]),
        "held_conditions": (conditions,),
        "independence": units,
    }
    criteria = {
        "mode": "confirmation",
        "held_conditions": (conditions,),
        "controls": (comparator,),
        "independent_unit": units,
        "sample": sampling,
        "denominator": sampling,
        "blinding": exposure,
        "metrics": (scorer,),
        "scoring": scorer,
        "effect": effect,
        "criteria": effect,
        "analysis": plan["analysis_code_ref"],
        "missing": plan["stopping_rule_ref"],
        "multiplicity": error,
        "stopping": plan["stopping_rule_ref"],
        "method_version": objects[bindings["plugin"]],
        "predictions": (plan["claim_ref"],),
    }
    if (
        any(getattr(profile, k) != v for k, v in required.items())
        or any(getattr(experiment, k) != v for k, v in criteria.items())
        or [a.name for a in experiment.arms] != objects[comparator]
        or any(a.intervention != comparator or a.allocation != allocation for a in experiment.arms)
        or manifest.scoring_version != scorer
        or manifest.protocol_version != archive["protocol"]
        or manifest.method_version != experiment.method_version
        or manifest.resources != experiment.resources
    ):
        raise Rejected("frozen_criteria_mismatch")


def check_foundation_support(
    db: Connection, ctx: CommandContext, spec: JudgmentSpec
) -> UUID | None:
    if spec.assessment != Assessment.SUPPORTS or spec.analysis_mode != AnalysisMode.PREREGISTERED:
        return None
    goal = db.execute(
        """SELECT h.goal_id,r.version_ref FROM claim_head h JOIN claim_revision r
        ON (r.project_id,r.lead_id,r.rev)=(h.project_id,h.id,h.current_rev) WHERE (h.project_id,h.id)=(%s,%s)
        AND EXISTS(SELECT FROM research_version v WHERE (v.project_id,v.goal_ref)=(h.project_id,h.goal_id)
        AND v.kind='program')""",
        (ctx.project, spec.claim_ref),
    ).fetchone()
    if goal is None:
        return None  # Historical programs retain their original contract.
    binding = db.execute(
        """SELECT m.version_ref,p.payload,p.version_ref FROM research_version m
        CROSS JOIN LATERAL jsonb_array_elements(m.links) l
        JOIN research_version p ON (p.project_id,p.version_ref)=(%s,(l->>'version_ref')::uuid)
        WHERE m.project_id=%s AND m.goal_ref=%s AND m.kind='research_manifest'
        AND m.payload->>'snapshot_ref'=%s AND p.kind='evidence_profile'
        AND p.payload->>'claim_ref'=%s""",
        (ctx.project, ctx.project, goal[0], str(spec.snapshot_ref), str(spec.claim_ref)),
    ).fetchone()
    if binding is None:
        raise Rejected("evidence_profile_required")
    manifest, data, profile_ref = binding
    withdrawn, sources = version_ancestry(db, ctx, manifest)
    checked_sources(db, ctx, sources)
    if withdrawn:
        raise Rejected("withdrawn_reference")
    profile = EvidenceProfile.model_validate(data)
    if profile.claim_version_ref != goal[1]:
        raise Rejected("claim_version_mismatch")
    if spec.criteria_ref != str(profile_ref) or spec.scope != profile.scope:
        raise Rejected("frozen_criteria_mismatch")
    analysis = db.execute(
        """SELECT a.report,f.archive,s.scorer,a.analyst,
        (SELECT count(DISTINCT u.source_id) FROM confirmed_unit u
         WHERE (u.project_id,u.analysis_id)=(a.project_id,a.id)) AS independent_units
        FROM confirmation_analysis a JOIN confirmation_scores s USING(project_id,batch_id)
        JOIN frozen_snapshot f ON (f.project_id,f.id)=(a.project_id,a.snapshot_id)
        WHERE (a.project_id,a.id,a.snapshot_id)=(%s,%s,%s) AND a.mode='formal' AND a.prior_id IS NULL
        AND NOT EXISTS(SELECT FROM confirmation_withdrawal w
            WHERE (w.project_id,w.protocol_id)=(f.project_id,f.protocol_id))""",
        (ctx.project, spec.analysis_ref, spec.snapshot_ref),
    ).fetchone()
    if analysis is None:
        raise Rejected("verified_evidence_required")
    report, archive, scorer, analyst, units = analysis
    if (
        ctx.actor in (scorer, analyst)
        or db.execute(
            """
        WITH RECURSIVE lineage AS (
            SELECT version_ref,actor_ref,links FROM research_version WHERE project_id=%s AND version_ref=%s
            UNION SELECT v.version_ref,v.actor_ref,v.links FROM lineage c CROSS JOIN LATERAL jsonb_array_elements(c.links) l
                JOIN research_version v ON (v.project_id,v.version_ref)=(%s,(l->>'version_ref')::uuid)
        ) SELECT FROM lineage l JOIN actor a ON a.id=l.actor_ref JOIN actor judge ON judge.id=%s
          WHERE a.team_id=judge.team_id""",
            (ctx.project, manifest, ctx.project, ctx.actor),
        ).fetchone()
    ):
        raise Rejected("independence_unmet")
    plan = archive["plan"]
    if (
        archive["objects"].get(archive["bindings"]["plugin"]) != "paired-counter@1"
        or report.get("verdict") != "support"
        or report.get("excluded") != 0
        or not report.get("interval")
        or report.get("effective_units") != units
        or spec.unit_definition_ref != plan["unit_rule_ref"]
        or spec.independent_units != units
        or units < profile.minimum_units
        or scorer == analyst
    ):
        raise Rejected("verified_evidence_required")
    # The existing blinded paired-counter method can attest repeated controlled observations
    # and prespecified scored predictions. It has no intervention or generalization validator.
    observed = {"E3"}
    if units >= 2:
        observed.update(("E1", "E2"))
    if not set(profile.required) <= observed:
        raise Rejected("verified_evidence_required")
    return UUID(str(manifest))
