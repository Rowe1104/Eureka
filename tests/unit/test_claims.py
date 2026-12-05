"""Unit tests for DEV-016 deterministic claim lifecycle, ancestry acyclicity and judgment rules."""

from uuid import uuid4

import pytest

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ClaimRelationKind,
    ClaimRelationSpec,
    JudgmentDisposition,
    JudgmentSpec,
    LeadDisposition,
    LeadState,
    ParentRevision,
    SynthesisSpec,
    lead_transition,
    validate_ancestry_acyclic,
)


def test_lead_lifecycle_transitions_and_guards() -> None:
    assert (
        lead_transition(
            LeadState.CANDIDATE,
            LeadDisposition.INVESTIGATE,
            discriminator="",
            reason="start investigation",
        )
        == LeadState.INVESTIGATING
    )
    assert (
        lead_transition(
            LeadState.INVESTIGATING,
            LeadDisposition.CONTINUE,
            discriminator="swap scorer while holding inputs fixed",
            reason="counter-example requires follow-up",
        )
        == LeadState.CONTINUED
    )
    with pytest.raises(Rejected, match="missing_discriminator"):
        lead_transition(
            LeadState.INVESTIGATING,
            LeadDisposition.CONTINUE,
            discriminator="   ",
            reason="missing question",
        )
    with pytest.raises(Rejected, match="missing_reopen_conditions"):
        lead_transition(
            LeadState.INVESTIGATING,
            LeadDisposition.DEFER,
            discriminator="",
            reason="budget exhausted",
            reopen_conditions=(),
        )
    assert (
        lead_transition(
            LeadState.INVESTIGATING,
            LeadDisposition.DEFER,
            discriminator="",
            reason="budget exhausted",
            reopen_conditions=("independent_source", "budget_restored"),
        )
        == LeadState.DEFERRED
    )
    with pytest.raises(Rejected, match="reopen_condition_unmet"):
        lead_transition(
            LeadState.DEFERRED,
            LeadDisposition.REOPEN,
            discriminator="recheck",
            reason="partial condition only",
            reopens_rev=2,
            existing_reopen_conditions=("independent_source", "budget_restored"),
            satisfied_conditions=("independent_source",),
            has_new_sources=True,
        )
    with pytest.raises(Rejected, match="reopen_condition_unmet"):
        lead_transition(
            LeadState.DEFERRED,
            LeadDisposition.REOPEN,
            discriminator="recheck",
            reason="no new source material",
            reopens_rev=2,
            existing_reopen_conditions=("independent_source",),
            satisfied_conditions=("independent_source",),
            has_new_sources=False,
        )
    assert (
        lead_transition(
            LeadState.DEFERRED,
            LeadDisposition.REOPEN,
            discriminator="recheck",
            reason="independent source arrived and budget restored",
            reopens_rev=2,
            existing_reopen_conditions=("independent_source", "budget_restored"),
            satisfied_conditions=("independent_source", "budget_restored"),
            has_new_sources=True,
        )
        == LeadState.INVESTIGATING
    )
    with pytest.raises(Rejected, match="illegal_lead_transition"):
        lead_transition(
            LeadState.CANDIDATE,
            LeadDisposition.REOPEN,
            discriminator="x",
            reason="cannot reopen active candidate",
            reopens_rev=1,
            has_new_sources=True,
        )


def test_ancestry_acyclic_rejects_self_and_cycles() -> None:
    a, b, c = uuid4(), uuid4(), uuid4()
    validate_ancestry_acyclic([(b, a)], [(c, b)])
    with pytest.raises(Rejected, match="cyclic_claim_ancestry"):
        validate_ancestry_acyclic([], [(a, a)])
    with pytest.raises(Rejected, match="cyclic_claim_ancestry"):
        validate_ancestry_acyclic([(b, a)], [(a, b)])
    with pytest.raises(Rejected, match="cyclic_claim_ancestry"):
        validate_ancestry_acyclic([(b, a), (c, b)], [(a, c)])


def test_relation_and_synthesis_validation() -> None:
    a, b = uuid4(), uuid4()
    with pytest.raises(Rejected, match="cyclic_claim_ancestry"):
        ClaimRelationSpec(
            family_ref=uuid4(),
            kind=ClaimRelationKind.COMPETES,
            from_lead_id=a,
            from_rev=1,
            to_lead_id=a,
            to_rev=2,
            reason="self link forbidden",
            source_refs=(),
        ).validate()

    # Coexistence without new_prediction is valid (no synthesis test dispatched).
    SynthesisSpec(
        goal_id=uuid4(),
        family_ref=uuid4(),
        parents=(ParentRevision(a, 1), ParentRevision(b, 1)),
        analysis_id=uuid4(),
        source_refs=(uuid4(),),
        counter_evidence_refs=(),
        scope="batch-1",
        reason="both mechanisms coexist",
    ).validate()

    # Synthesis with new_prediction requires statement and discriminator.
    with pytest.raises(Rejected, match="missing_discriminator"):
        SynthesisSpec(
            goal_id=uuid4(),
            family_ref=uuid4(),
            parents=(ParentRevision(a, 1), ParentRevision(b, 1)),
            analysis_id=uuid4(),
            source_refs=(uuid4(),),
            counter_evidence_refs=(),
            scope="batch-1",
            reason="composite prediction",
            statement="Combined effect",
            new_prediction="Residual remains positive after debiasing",
            discriminator="   ",
        ).validate()


def test_judgment_scientific_rules() -> None:
    base = JudgmentSpec(
        claim_ref=uuid4(),
        analysis_ref=uuid4(),
        snapshot_ref=uuid4(),
        criteria_ref="crit@1",
        source_refs=(uuid4(),),
        base_version=0,
        assessment=Assessment.SUPPORTS,
        disposition=JudgmentDisposition.CONTINUE,
        analysis_mode=AnalysisMode.PREREGISTERED,
        reason="confirmed on independent paired worlds",
        alternative="scorer bias",
        next_question="check boundary condition",
        scope="paired-worlds@1",
        independent_units=2,
        unit_definition_ref="paired-world@1",
        cost_units=4,
        missing_conditions=(),
    )
    base.validate({"mode": "formal", "verdict": "support", "new_units": 2, "included": 2})

    # Recompute, post_hoc, exploratory, or untyped analyses cannot claim preregistered.
    with pytest.raises(Rejected, match="invalid_analysis_mode"):
        base.validate({"mode": "recompute", "verdict": "support", "new_units": 0})
    with pytest.raises(Rejected, match="invalid_analysis_mode"):
        base.validate({"mode": "exploratory", "verdict": "support", "new_units": 2, "included": 2})
    with pytest.raises(Rejected, match="invalid_analysis_mode"):
        base.validate({"mode": "post_hoc", "verdict": "support", "new_units": 2, "included": 2})
    with pytest.raises(Rejected, match="invalid_analysis_mode"):
        base.validate({})
    recompute_post_hoc = JudgmentSpec(
        **{
            **base.__dict__,
            "analysis_mode": AnalysisMode.POST_HOC,
            "independent_units": 1,
        }
    )
    with pytest.raises(Rejected, match="independence_unmet"):
        recompute_post_hoc.validate({"mode": "recompute", "verdict": "support", "new_units": 0})

    # Missing conditions cannot upgrade to supports.
    with_missing = JudgmentSpec(**{**base.__dict__, "missing_conditions": ("independent-scorer",)})
    with pytest.raises(Rejected, match="incomparable_conditions"):
        with_missing.validate()

    # Incomparable analysis cannot upgrade to supports.
    with pytest.raises(Rejected, match="incomparable_conditions"):
        base.validate(
            {
                "mode": "formal",
                "verdict": "insufficient",
                "new_units": 2,
                "included": 0,
                "incomparable_count": 2,
            }
        )

    # Insufficient verdict cannot produce preregistered supports.
    with pytest.raises(Rejected, match="independence_unmet"):
        base.validate({"mode": "formal", "verdict": "insufficient", "new_units": 2, "included": 2})

    # base_version >= 1 requires previous_judgment_ref.
    with pytest.raises(Rejected, match="schema_invalid"):
        JudgmentSpec(
            **{**base.__dict__, "base_version": 1, "previous_judgment_ref": None}
        ).validate()
