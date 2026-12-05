"""Private application entry for configured offline studies. DARE owns every write."""

from dataclasses import replace
from typing import Any
from uuid import UUID

from eureka import paired_counter
from eureka.dare.domain.authority import CommandContext
from eureka.dare.domain.research import Goal, ProposalReceipt
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_research import PostgresResearch
from eureka.research_sdk import FrozenMethod, Release, ResearchProtocol, Stage


class _AnalysisInvocation(FrozenMethod):
    """Fresh per command. Only the transaction resolves the batch's exact rules snapshot."""

    def __init__(self, project: UUID, *, recomputing: bool) -> None:
        super().__init__(project)
        self.recomputing = recomputing
        self.historical_counter = False

    def validate(self, archive: dict[str, Any], package: dict[str, Any]) -> None:
        self.snapshot = UUID(package["snapshot"])
        self.historical_counter = (
            self.recomputing
            and "research_method" not in archive
            and "research_project" not in archive
        )
        if self.historical_counter:
            # DEV-015/017 already produced immutable paired-counter@1 archives before
            # the SDK existed. Its original validator checks code, environment and scorer.
            paired_counter.validate(archive, package)
        else:
            super().validate(archive, package)

    def analyze(self, inputs: list[dict[str, Any]], archive: dict[str, Any]) -> dict[str, Any]:
        if self.historical_counter:
            return paired_counter.analyze(inputs, archive)
        return super().analyze(inputs, archive)


class OfflineStudy:
    def __init__(self, database: str, release: Release) -> None:
        self.database = database
        self.protocol = ResearchProtocol(release)
        self.research = PostgresResearch(database)

    def create_goal(self, ctx: CommandContext, goal: Goal) -> UUID:
        return self.research.create_goal(ctx, replace(goal, question=self.protocol.question))

    def propose(
        self,
        ctx: CommandContext,
        goal: UUID,
        source: UUID,
        stage: Stage,
        *,
        snapshot: UUID | None = None,
    ) -> ProposalReceipt:
        body = self.protocol.proposal(stage, source, snapshot=snapshot)
        event = self.research.record_proposal(ctx, goal, body)
        return self.research.proposal_receipt(ctx, event)

    def analyze(
        self,
        ctx: CommandContext,
        batch: UUID,
        *,
        prior: UUID | None = None,
        rules: UUID | None = None,
    ) -> UUID:
        # The default release applies to new work. The method is always selected from
        # the authorized frozen archive in the same transaction as the recorded result.
        host = PostgresConfirmation(
            self.database,
            _AnalysisInvocation(ctx.project, recomputing=prior is not None and rules is None),
        )
        return host.analyze(ctx, batch, prior=prior, rules=rules)
