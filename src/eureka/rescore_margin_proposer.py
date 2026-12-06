"""Offline candidate for the paired-observation proposal port."""

from dataclasses import replace

from eureka.dare.domain.research import Proposal
from eureka.synthetic_proposer import ResearchContext, SyntheticProposer


class RescoreMarginProposer(SyntheticProposer):
    version = "rescore-margin-rule@1"

    def propose(self, context: ResearchContext) -> Proposal:
        proposal = super().propose(context)
        if context.comparable and context.operation == "rescore" and abs(context.observation) == 2:
            return replace(
                proposal,
                requested_tasks=(),
                explanations=(),
                reason=f"{proposal.reason}; borderline rescore, wait for more evidence",
            )
        return proposal
