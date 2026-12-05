"""Private application entry for configured offline studies. DARE owns every write."""

from dataclasses import replace
from uuid import UUID

from eureka.dare.domain.authority import CommandContext
from eureka.dare.domain.research import Goal, ProposalReceipt
from eureka.dare.postgres_confirmation import PostgresConfirmation
from eureka.dare.postgres_research import PostgresResearch
from eureka.research_sdk import FrozenMethod, Release, ResearchProtocol, Stage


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
        snapshot: UUID,
        *,
        prior: UUID | None = None,
        rules: UUID | None = None,
    ) -> UUID:
        # The default release applies to new work. The method is always selected from
        # the authorized frozen archive in the same transaction as the recorded result.
        host = PostgresConfirmation(self.database, FrozenMethod(ctx.project, snapshot))
        return host.analyze(ctx, batch, prior=prior, rules=rules)
