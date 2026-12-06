"""Pure, offline proposal port. No database, executor, scorer key or hidden world input."""

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from eureka.dare.domain.research import Explanation, Proposal, Step

VERSION = "paired-observation-rule@1"
PROTOCOL = "private-paired-counter@1"
CAPS = {"action": 2, "world_tick": 2}
ALTERNATIVES = (
    Explanation("Measured response changed", "The difference persists under independent rescoring"),
    Explanation("Shared scoring changed", "The difference shrinks under independent rescoring"),
)


@dataclass(frozen=True)
class ResearchContext:
    question: str
    source: UUID
    source_version: str
    artifact: UUID
    artifact_version: str
    observation: int
    operation: str
    comparable: bool


class ResearchProposer(Protocol):
    version: str

    def propose(self, context: ResearchContext) -> Proposal: ...


class SyntheticProposer:
    version = VERSION

    def propose(self, context: ResearchContext) -> Proposal:
        phase: Literal["pilot", "formal"] = "pilot"
        name = ""
        if not context.comparable:
            name = "recover_configuration"
        elif abs(context.observation) > 1:
            if context.operation == "observe":
                name = "rescore"
            elif context.operation == "rescore":
                name, phase = "confirm", "formal"
        steps = (Step(name, name, "obs@1", 60, CAPS.copy(), phase=phase),) if name else ()
        return Proposal(
            context.question,
            (context.source,),
            ALTERNATIVES if steps else (),
            "Hold input fixed, compare independently scored observations",
            steps,
            f"{self.version} {context.operation}={context.observation} "
            f"from {context.artifact}@{context.artifact_version}; comparable={context.comparable}",
        )
